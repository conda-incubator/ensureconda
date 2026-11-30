package cmd

import (
	"fmt"
	pep440 "github.com/aquasecurity/go-pep440-version"
	"io/ioutil"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	log "github.com/sirupsen/logrus"
)

var pathExt = ""

func initTetEnv() {
	log.SetLevel(log.DebugLevel)
	if runtime.GOOS == "windows" {
		pathExt = ".exe"
	}
	dir, err := ioutil.TempDir(".", "")
	if err != nil {
		log.Fatal(err)
	}
	TestSitePath = dir
}

func TestInstallMicromamba(t *testing.T) {
	initTetEnv()
	defer os.RemoveAll(TestSitePath)
	defer func() { TestSitePath = "" }()

	tests := []struct {
		name    string
		want    string
		wantErr bool
	}{
		{"simple",
			filepath.Join(TestSitePath, fmt.Sprintf("micromamba%s", pathExt)),
			false,
		},
		// TODO: Add test cases.
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {

			got, err := InstallMicromamba()
			if (err != nil) != tt.wantErr {
				t.Errorf("InstallMicromamba() error = %v, wantErr %v", err, tt.wantErr)
				return
			}
			gotClean := filepath.Clean(got)
			wantClean, err := filepath.Abs(tt.want)
			if err != nil {
				t.Fatal(err)
			}

			if gotClean != wantClean {
				t.Errorf("InstallMicromamba() got = %v, want %v", gotClean, wantClean)
			}
		})
	}
}

func TestChannelName(t *testing.T) {
	for _, tt := range []struct{ channel, want string }{
		{"", "conda-forge"},
		{"conda-forge", "conda-forge"},
		{"Team_42", "Team_42"},
		{"-_7_-", "-_7_-"},
		{"---", ""},
		{"_", ""},
		{"café", ""},
		{"٢", ""},
		{"bad/channel", ""},
		{"a.b", ""},
		{"a b", ""},
	} {
		t.Run(tt.channel, func(t *testing.T) {
			t.Setenv("ENSURECONDA_CONDA_STANDALONE_CHANNEL", tt.channel)
			got, err := getChannelName()
			if got != tt.want || (err != nil) != (tt.want == "") {
				t.Errorf("getChannelName() = %q, %v for %q; want %q", got, err, tt.channel, tt.want)
			}
		})
	}
}

func TestCachedStandaloneIgnoresDownloadChannel(t *testing.T) {
	skipOnWindows(t)
	useSitePath(t)
	t.Setenv("ENSURECONDA_CONDA_STANDALONE_CHANNEL", "bad/channel")
	target := targetExeFilename("conda_standalone")
	standIn(t, target, "echo conda 25.1")
	if got, err := InstallCondaStandalone(); got != target || err != nil {
		t.Errorf("InstallCondaStandalone() = %q, %v; want %q", got, err, target)
	}
	if _, err := installCondaStandalone(nil, true); err == nil || !strings.Contains(err.Error(), "invalid channel name") {
		t.Errorf("force install returned %v; want an invalid channel error", err)
	}
}

func TestInstallCondaStandalone(t *testing.T) {
	initTetEnv()
	defer os.RemoveAll(TestSitePath)
	defer func() { TestSitePath = "" }()

	tests := []struct {
		name    string
		want    string
		wantErr bool
	}{
		{"simple",
			filepath.Join(TestSitePath, fmt.Sprintf("conda_standalone%s", pathExt)),
			false,
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, err := InstallCondaStandalone()
			if (err != nil) != tt.wantErr {
				t.Errorf("InstallCondaStandalone() error = %v, wantErr %v", err, tt.wantErr)
				return
			}
			gotClean := filepath.Clean(got)
			wantClean, err := filepath.Abs(tt.want)
			if err != nil {
				t.Fatal(err)
			}

			if gotClean != wantClean {
				t.Errorf("InstallCondaStandalone() got = %v, want %v", gotClean, wantClean)
			}

			exeVersion, _ := pep440.Parse("4.8.0")
			version, err := executableWithMinVersion(nil, exeVersion, log.InfoLevel, "conda")(got)
			if (err != nil) != tt.wantErr {
				t.Errorf("InstallCondaStandalone() error = %v", err)
			}
			if version == nil {
				t.Errorf("InstallCondaStandalone() didn't match minimal versions")
			}

		})
	}
}
