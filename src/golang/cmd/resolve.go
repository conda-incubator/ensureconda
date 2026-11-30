package cmd

import (
	"context"
	"errors"
	"fmt"
	pep440 "github.com/aquasecurity/go-pep440-version"
	log "github.com/sirupsen/logrus"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

type versionCheck func(executable string) (*pep440.Version, error)

const versionProbeTimeout = 60 * time.Second

func runVersionProbe(executable string, timeout time.Duration) ([]byte, error) {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, executable, "--version")
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	// A launcher's child may keep stdout open after the launcher is killed.
	cmd.Cancel = func() error {
		err := cmd.Process.Kill()
		_ = stdout.Close()
		return err
	}
	var output []byte
	if err = cmd.Start(); err == nil {
		output, err = io.ReadAll(stdout)
		if waitErr := cmd.Wait(); waitErr != nil {
			err = waitErr
		}
	}
	if deadlineErr := ctx.Err(); deadlineErr != nil {
		return nil, fmt.Errorf("--version timed out after %g seconds: %w", timeout.Seconds(), deadlineErr)
	}
	return output, err
}

func executableWithMinVersion(obs *observer, minVersion pep440.Version, rejectionLevel log.Level, prefixes ...string) versionCheck {
	return func(executable string) (*pep440.Version, error) {
		return checkExecutableMinVersion(obs, executable, minVersion, rejectionLevel, prefixes...)
	}
}

func checkExecutableMinVersion(obs *observer, executable string, minVersion pep440.Version, rejectionLevel log.Level, prefixes ...string) (*pep440.Version, error) {
	stdout, err := obs.versionOutput(executable)
	entry := log.WithFields(log.Fields{
		"executable":    executable,
		"versionOutput": string(stdout),
		"minVersion":    minVersion.String(),
	})
	entry.Debug("Detecting executable version")
	if err != nil {
		entry.WithError(err).Debug("Skipping executable: could not determine its version")
		log.StandardLogger().Logf(rejectionLevel, "Rejected %s: could not check version: %v", executable, err)
		return nil, err
	}
	version, err := parseExecutableVersion(string(stdout), prefixes...)
	if err != nil {
		entry.WithError(err).Debug("Skipping executable: could not determine its version")
		log.StandardLogger().Logf(rejectionLevel, "Rejected %s: could not check version: %v", executable, err)
		return nil, err
	}
	if version == nil || version.LessThan(minVersion) {
		entry.WithField("version", version).Debug("No acceptable executable version found")
		foundVersion := "unknown version"
		if version != nil {
			foundVersion = normalizedVersion(*version)
		}
		log.StandardLogger().Logf(rejectionLevel, "Rejected %s %s: requires >=%s", executable, foundVersion, minVersion.String())
		return nil, nil
	}
	return version, nil
}

// A malformed declaration is authoritative. In particular, mamba 1 must not
// satisfy its minimum using the version of its bundled conda.
func parseExecutableVersion(output string, prefixes ...string) (*pep440.Version, error) {
	if !utf8.ValidString(output) {
		return nil, errors.New("version output is not valid UTF-8")
	}
	// Python's strip/split also consider these four control characters whitespace.
	isSpace := func(r rune) bool { return unicode.IsSpace(r) || r >= '\x1c' && r <= '\x1f' }
	output = strings.ReplaceAll(strings.TrimFunc(output, isSpace), "\r\n", "\n")
	output = strings.Map(func(r rune) rune {
		// Preserve empty lines as Python's str.splitlines() does.
		switch r {
		case '\r', '\v', '\f', '\x1c', '\x1d', '\x1e', '\u0085', '\u2028', '\u2029':
			return '\n'
		}
		return r
	}, output)
	var lines [][]string
	for line := range strings.SplitSeq(output, "\n") {
		lines = append(lines, strings.FieldsFunc(line, isSpace))
	}
	for _, prefix := range prefixes {
		word := executableVersionWord(lines, prefix)
		if word == "" {
			continue
		}
		version, err := pep440.Parse(word)
		if err != nil {
			return nil, err
		}
		if base, err := pep440.Parse(version.BaseVersion()); err == nil && base.Equal(pep440.MustParse("0")) {
			return nil, nil
		}
		return &version, nil
	}
	return nil, nil
}

func executableVersionWord(lines [][]string, prefix string) string {
	name := prefix
	if name == "" {
		name = "micromamba"
	}
	var fallback string
	for _, words := range lines {
		if len(words) == 0 {
			continue
		}
		label := words[0]
		if label == "conda-standalone" || label == "conda_standalone" {
			label = "conda"
		}
		if label == name {
			if len(words) == 2 {
				return words[1]
			}
			if fallback == "" {
				fallback = words[len(words)-1]
			}
		}
	}
	if name == "conda" {
		return fallback
	}
	for _, words := range lines {
		if len(words) > 2 && (words[0] == "mamba" || words[0] == "micromamba") {
			continue
		}
		if len(words) == 1 {
			if _, err := pep440.Parse(words[0]); err == nil {
				return words[0]
			}
		}
		break
	}
	if prefix == "" && len(lines) > 0 && len(lines[0]) > 0 {
		return lines[0][len(lines[0])-1]
	}
	return fallback
}

// resolveExecutableWithVersion keeps the version that accepted the candidate,
// so reporting metadata doesn't need another call to --version.
func resolveExecutableWithVersion(name, dataDir string, check versionCheck) (*condaExecutable, error) {
	var override string
	if name == "conda" {
		override = condaExeFromEnv()
		if override != "" {
			if version, err := check(override); err == nil && version != nil {
				return newCondaExecutable(override, name, *version), nil
			}
		}
	}
	var version *pep440.Version
	path, err := ResolveExecutable(name, dataDir, func(path string) (bool, error) {
		if path == override || (runtime.GOOS == "windows" && strings.EqualFold(path, override)) {
			return false, nil
		}
		var err error
		version, err = check(path)
		return version != nil, err
	})
	if err != nil {
		return nil, err
	}
	return newCondaExecutable(path, name, *version), nil
}

func ResolveExecutable(executableName string, dataDir string, versionPredicate func(path string) (bool, error)) (string, error) {
	dirs := append([]string{dataDir}, filteredPathDirs()...)
	return findExecutableInDirs(executableName, dirs, versionPredicate)
}

func filteredPathDirs() []string {
	var dirs []string
	for _, dir := range filepath.SplitList(os.Getenv("PATH")) {
		if !strings.Contains(dir, filepath.Join(".pyenv", "shims")) {
			dirs = append(dirs, dir)
		}
	}
	return dirs
}

func condaExeFromEnv() string {
	value := os.Getenv("CONDA_EXE")
	if value == "" {
		return ""
	}
	if filepath.Base(value) == value {
		// The first executable on PATH is the override, even if its version is rejected.
		path, _ := findExecutableInDirs(value, filteredPathDirs(), func(string) (bool, error) { return true, nil })
		return path
	}
	path, err := pathForExecution(value)
	if err != nil || assertExecutable(path) != nil {
		return ""
	}
	return path
}

// defaultPathExt is used on Windows when PATHEXT is unset.
const defaultPathExt = ".COM;.EXE;.BAT;.CMD"

// executableCandidates returns the file names that may hold the executable at
// path. Windows identifies executables by extension, so try each extension
// from PATHEXT in order, as cmd.exe does.
func executableCandidates(path string, goos string, pathExt string) []string {
	if goos != "windows" {
		return []string{path}
	}
	if pathExt == "" {
		pathExt = defaultPathExt
	}
	var candidates []string
	for _, ext := range strings.Split(pathExt, ";") {
		if ext != "" {
			if strings.EqualFold(filepath.Ext(path), ext) {
				return []string{path}
			}
			candidates = append(candidates, path+ext)
		}
	}
	return candidates
}

func assertExecutable(file string) error {
	d, err := os.Stat(file)
	if err != nil {
		return err
	}
	m := d.Mode()
	if m.IsDir() {
		return os.ErrPermission
	}
	// Windows has no executable permission bits; Go reports regular files
	// there as 0666 or 0444, so the extension decides instead.
	if runtime.GOOS == "windows" || m&0111 != 0 {
		return nil
	}
	return os.ErrPermission
}

func FindExecutable(executableFileName string, searchPath string, predicate func(path string) (bool, error)) (string, error) {
	return findExecutableInDirs(executableFileName, filepath.SplitList(searchPath), predicate)
}

func pathForExecution(path string) (string, error) {
	absolute, err := filepath.Abs(path)
	if err != nil && filepath.Base(path) != path {
		// Even in an unlinked working directory, ../bin/conda can be run
		// directly without looking up the name on PATH.
		return path, nil
	}
	return absolute, err
}

func findExecutableInDirs(executableFileName string, directories []string, predicate func(path string) (bool, error)) (string, error) {
	log.
		WithField("searchDirectories", directories).
		WithField("executable", executableFileName).
		Debug("Searching for executable")
	for _, dir := range directories {
		// An empty entry refers to the working directory as well. Give the
		// predicate a path so exec.Command cannot look up the name again.
		path, err := pathForExecution(filepath.Join(dir, executableFileName))
		if err != nil {
			continue
		}
		for _, candidate := range executableCandidates(path, runtime.GOOS, os.Getenv("PATHEXT")) {
			if err := assertExecutable(candidate); err == nil {
				if result, err := predicate(candidate); err == nil && result {
					return candidate, nil
				}
			}
		}
	}
	return "", errors.New("could not find executable")
}
