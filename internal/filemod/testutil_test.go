package filemod

import "github.com/easydev-org/easy-vm-filemod/internal/vm"

func newTestConfig(dir string) vm.Config { return vm.Config{WorkDir: dir} }
