package cmd

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"runtime"
	"strings"
	"testing"
	"time"

	pep440 "github.com/aquasecurity/go-pep440-version"
	log "github.com/sirupsen/logrus"
)

func acceptAny(string) (bool, error) { return true, nil }

func TestVersionProbeTimesOutWhileChildHoldsOutput(t *testing.T) {
	path := filepath.Join(t.TempDir(), "conda")
	script := "#!/bin/sh\necho conda 25.1\nsleep 5\n"
	if runtime.GOOS == "windows" {
		path += ".cmd"
		script = "@echo off\r\necho conda 25.1\r\nping -n 6 127.0.0.1\r\n"
	}
	if err := os.WriteFile(path, []byte(script), 0755); err != nil {
		t.Fatal(err)
	}
	start := time.Now()
	_, err := runVersionProbe(path, 250*time.Millisecond)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("version probe error = %v, want deadline exceeded", err)
	}
	if !strings.Contains(err.Error(), "--version timed out after 0.25 seconds") {
		t.Errorf("version probe error omits the command or time limit: %v", err)
	}
	if elapsed := time.Since(start); elapsed >= 4*time.Second {
		t.Errorf("version probe waited %v for a launcher's child", elapsed)
	}
}

func TestParseExecutableVersion(t *testing.T) {
	for _, tt := range []struct {
		name, output, want string
		prefixes           []string
		wantErr            bool
	}{
		{"mamba v1", "mamba 1.5.12\nconda 24.11.3\n", "1.5.12", []string{"mamba", ""}, false},
		{"mamba v2", "2.9.0\n", "2.9.0", []string{"mamba", ""}, false},
		{"old mamba", "mamba 0.5.0\nconda 4.9.0\n", "0.5.0", []string{"mamba", ""}, false},
		{"invalid mamba", "mamba unknown\nconda 25.1.0\n", "", []string{"mamba", ""}, true},
		{"mamba line takes precedence", "conda 25.1.0\nmamba 1.5.12\n", "1.5.12", []string{"mamba", ""}, false},
		{"first micromamba line", "0.1.0\n2.9.0\n", "0.1.0", []string{""}, false},
		{"invalid first line", "warning: something\n2.9.0\n", "", []string{""}, true},
		{"first conda line", "conda 4.0.0\nconda 25.1.0\n", "4.0.0", []string{"conda"}, false},
		{"wrapper banner", "conda-wrapper 9\nconda 24.1.2", "24.1.2", []string{"conda"}, false},
		{"conda banner", "conda shell integration enabled\nconda 24.1.2", "24.1.2", []string{"conda"}, false},
		{"standalone label", "conda-standalone 24.1.2", "24.1.2", []string{"conda"}, false},
		{"mamba banner", "mamba shell integration enabled\r\n2.9.0", "2.9.0", []string{"mamba", ""}, false},
		{"empty line after banner", "mamba shell integration enabled\n\n2.9.0", "", []string{"mamba", ""}, true},
		{"zero version", "0.0.0\n", "", []string{""}, false},
		{"conda placeholder", "conda 0.0.0.dev0+placeholder\n", "", []string{"conda"}, false},
		{"zero with local label", "0+unknown\n", "", []string{""}, false},
		{"nonzero patch", "0.0.1\n", "0.0.1", []string{""}, false},
		{"nonzero fourth number", "0.0.0.1\n", "0.0.0.1", []string{""}, false},
		{"trailing space", "2.9.0 \n", "2.9.0", []string{""}, false},
		{"tab", "micromamba\t2.9.0\n", "2.9.0", []string{""}, false},
		{"outer whitespace", "\n \tconda 25.1.0\t \r\n", "25.1.0", []string{"conda"}, false},
		{"carriage return", "warning\rconda 25.1.0\r", "25.1.0", []string{"conda"}, false},
		{"unicode whitespace", "\u2003conda\u00a025.1.0\u2003", "25.1.0", []string{"conda"}, false},
		{"unicode line separator", "warning\u2028conda 25.1.0", "25.1.0", []string{"conda"}, false},
		{"control whitespace", "\x1fconda\x1f25.1.0\x1f", "25.1.0", []string{"conda"}, false},
		{"no matching prefix", "2.9.0\n", "", []string{"conda"}, false},
		{"empty", "\n \t", "", []string{""}, false},
		{"invalid UTF-8", "2.9.0\n\xff", "", []string{""}, true},
	} {
		t.Run(tt.name, func(t *testing.T) {
			version, err := parseExecutableVersion(tt.output, tt.prefixes...)
			if (err != nil) != tt.wantErr {
				t.Fatalf("parseExecutableVersion() error = %v, want error: %v", err, tt.wantErr)
			}
			got := ""
			if version != nil {
				got = version.String()
			}
			if got != tt.want {
				t.Errorf("parseExecutableVersion() = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestExecutableVersionRejectionDiagnostics(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the stand-in executables are shell scripts")
	}
	for _, tt := range []struct {
		name, script, message, reason string
		wantErr                       bool
	}{
		{"execution error", "exit 7", "Skipping executable", "exit status 7", true},
		{"parse error", "echo 'warning: x'", "Skipping executable", "malformed version: x", true},
		{"below minimum", "printf '0.1.0\\n2.9.0\\n'", "No acceptable executable version found", "version=0.1.0", false},
		{"empty output", "exit 0", "No acceptable executable version found", "version=\"<nil>\"", false},
		{"zero version", "echo 0.0.0.dev0+placeholder", "No acceptable executable version found", "version=\"<nil>\"", false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "micromamba")
			if err := os.WriteFile(path, []byte("#!/bin/sh\n"+tt.script+"\n"), 0755); err != nil {
				t.Fatal(err)
			}
			var output bytes.Buffer
			previousOutput, previousLevel := log.StandardLogger().Out, log.GetLevel()
			log.SetOutput(&output)
			log.SetLevel(log.DebugLevel)
			t.Cleanup(func() {
				log.SetOutput(previousOutput)
				log.SetLevel(previousLevel)
			})
			_, err := executableWithMinVersion(nil, pep440.MustParse(DefaultMinMambaVersion), log.InfoLevel, "")(path)
			if (err != nil) != tt.wantErr {
				t.Fatalf("version check error = %v, want error: %v", err, tt.wantErr)
			}
			var rejection string
			for _, line := range strings.Split(output.String(), "\n") {
				if strings.Contains(line, tt.message) {
					rejection = line
				}
			}
			for _, want := range []string{"level=debug", tt.message, path, "minVersion=" + DefaultMinMambaVersion, tt.reason} {
				if !strings.Contains(rejection, want) {
					t.Errorf("rejection log %q does not contain %q", rejection, want)
				}
			}
		})
	}
}

func TestExecutableCandidates(t *testing.T) {
	tests := []struct {
		name    string
		path    string
		goos    string
		pathExt string
		want    []string
	}{
		{"unix ignores PATHEXT", "tool", "linux", ".EXE", []string{"tool"}},
		{"windows uses PATHEXT", "tool", "windows", ".COM;.EXE;.BAT", []string{"tool.COM", "tool.EXE", "tool.BAT"}},
		{"windows default PATHEXT", "tool", "windows", "", []string{"tool.COM", "tool.EXE", "tool.BAT", "tool.CMD"}},
		{"windows skips empty entries", "tool", "windows", ".EXE;;.BAT;", []string{"tool.EXE", "tool.BAT"}},
		{"windows preserves a recognized suffix", "tool.exe", "windows", ".COM;.EXE", []string{"tool.exe"}},
		{"windows appends to an unrecognized suffix", "tool.py", "windows", ".COM;.EXE", []string{"tool.py.COM", "tool.py.EXE"}},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := executableCandidates(tt.path, tt.goos, tt.pathExt)
			if !reflect.DeepEqual(got, tt.want) {
				t.Errorf("executableCandidates() = %v, want %v", got, tt.want)
			}
		})
	}
}

func TestFindExecutable(t *testing.T) {
	t.Setenv("PATHEXT", ".EXE")
	dir := t.TempDir()
	fileName := "tool"
	if runtime.GOOS == "windows" {
		fileName = "tool.EXE"
	}
	want := filepath.Join(dir, fileName)
	if err := os.WriteFile(want, nil, 0755); err != nil {
		t.Fatal(err)
	}

	t.Chdir(dir)
	for _, searchPath := range []string{dir, ".", string(os.PathListSeparator) + "empty"} {
		got, err := FindExecutable("tool", searchPath, func(path string) (bool, error) {
			if path != want {
				t.Errorf("checking %q, want %q", path, want)
			}
			return true, nil
		})
		if err != nil || got != want {
			t.Errorf("FindExecutable(%q) = %q, %v; want %q", searchPath, got, err, want)
		}
	}
}

func TestResolveExecutableIgnoresCondaExe(t *testing.T) {
	t.Setenv("PATH", "")
	t.Setenv("PATHEXT", ".EXE")
	name := "conda"
	if runtime.GOOS == "windows" {
		name += ".EXE"
	}
	override := filepath.Join(t.TempDir(), name)
	if err := os.WriteFile(override, nil, 0755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("CONDA_EXE", override)
	if got, err := ResolveExecutable("conda", t.TempDir(), acceptAny); err == nil {
		t.Fatalf("ResolveExecutable found %q outside the data directory and PATH", got)
	}
}

func TestResolveExecutableDataDirectoryWithPathSeparator(t *testing.T) {
	t.Setenv("PATHEXT", ".EXE")
	dir := filepath.Join(t.TempDir(), "with"+string(os.PathListSeparator)+"separator")
	if err := os.Mkdir(dir, 0755); err != nil {
		t.Fatal(err)
	}
	pathDir := t.TempDir()
	t.Setenv("PATH", pathDir)
	fileName := "tool"
	if runtime.GOOS == "windows" {
		fileName += ".EXE"
	}
	// The data directory still takes precedence over a candidate on PATH.
	for _, parent := range []string{dir, pathDir} {
		if err := os.WriteFile(filepath.Join(parent, fileName), nil, 0755); err != nil {
			t.Fatal(err)
		}
	}
	want := filepath.Join(dir, fileName)
	got, err := ResolveExecutable("tool", dir, acceptAny)
	if err != nil || got != want {
		t.Fatalf("ResolveExecutable() = %q, %v; want %q", got, err, want)
	}
}

func TestEmptyPathSkipsTheWorkingDirectory(t *testing.T) {
	t.Chdir(t.TempDir())
	t.Setenv("PATHEXT", ".EXE")
	t.Setenv("PATH", "")
	name := "tool"
	if runtime.GOOS == "windows" {
		name += ".EXE"
	}
	if err := os.WriteFile(name, nil, 0755); err != nil {
		t.Fatal(err)
	}
	if got, err := ResolveExecutable("tool", t.TempDir(), acceptAny); err == nil {
		t.Fatalf("found %q in the working directory with an empty PATH", got)
	}
}

func TestDirectoryQualifiedPathsInRemovedWorkingDirectory(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("uses .. from an unlinked working directory")
	}
	root := t.TempDir()
	for _, name := range []string{"bin", "data", "work"} {
		if err := os.Mkdir(filepath.Join(root, name), 0755); err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range []string{"bin", "data"} {
		standIn(t, filepath.Join(root, name, "conda"), "echo conda 25.1")
	}
	work := filepath.Join(root, "work")
	t.Chdir(work)
	if err := os.Remove(work); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", "../bin")
	for _, tt := range []struct{ dataDir, want string }{
		{"../data", "../data/conda"},
		{"../empty", "../bin/conda"},
	} {
		t.Setenv("ENSURECONDA_DATA_DIR", tt.dataDir)
		got, err := EnsureConda(false, false, true, false, true)
		if err != nil || got != tt.want {
			t.Errorf("search = %q, %v; want %q", got, err, tt.want)
		}
	}
	t.Setenv("ENSURECONDA_DATA_DIR", "../data")
	serveForceInstall(t)
	if got, err := InstallMicromamba(); err != nil || got != "../data/micromamba" {
		t.Errorf("install = %q, %v; want ../data/micromamba", got, err)
	}
}

func TestFindExecutableSkipsNonExecutable(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows has no executable permission bits")
	}
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "tool"), nil, 0644); err != nil {
		t.Fatal(err)
	}

	if got, err := FindExecutable("tool", dir, acceptAny); err == nil {
		t.Errorf("FindExecutable() = %v, want an error for a non-executable file", got)
	}
}

func TestVersionRejectionIsVisibleAtDefaultVerbosity(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the stand-in executable is a shell script")
	}
	path := filepath.Join(t.TempDir(), "micromamba")
	if err := os.WriteFile(path, []byte("#!/bin/sh\necho 0.1.0\n"), 0755); err != nil {
		t.Fatal(err)
	}
	messages := captureLog(t)
	version, err := checkExecutableMinVersion(nil, path, pep440.MustParse(DefaultMinMambaVersion), log.InfoLevel, "")
	if err != nil || version != nil {
		t.Fatalf("check = %v, %v; want rejection", version, err)
	}
	if got := messages.next(t); !strings.Contains(got, "requires >="+DefaultMinMambaVersion) {
		t.Fatalf("missing rejection reason: %s", got)
	}
}
