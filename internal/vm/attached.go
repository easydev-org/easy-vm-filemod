package vm

import (
	"encoding/json"
	"fmt"
	"time"
)

// Attached is a hot-plugged disk in the running VM.
type Attached struct {
	vm     *VM
	Path   string
	Format string
	node   string
	devID  string
}

func (a *Attached) waitDevice() error {
	deadline := time.Now().Add(60 * time.Second)
	for time.Now().Before(deadline) {
		if !a.present() {
			return nil
		}
		time.Sleep(300 * time.Millisecond)
	}
	return fmt.Errorf("usb-storage device %s never appeared in QMP", a.devID)
}

func (a *Attached) present() bool {
	raw, err := a.vm.qmp.Execute("query-pci", nil)
	if err != nil {
		return false
	}
	var pci []struct {
		Devices []struct {
			QdevID string `json:"qdev_id"`
		} `json:"devices"`
	}
	if err := json.Unmarshal(raw, &pci); err != nil {
		return false
	}
	for _, d := range pci {
		for _, dev := range d.Devices {
			if dev.QdevID == a.devID {
				return true
			}
		}
	}
	return false
}

// Detach removes the device and releases its block backend, retrying until the guest lets go.
func (a *Attached) Detach() error {
	_, _ = a.vm.qmp.Execute("device_del", map[string]any{"id": a.devID})
	deadline := time.Now().Add(30 * time.Second)
	for time.Now().Before(deadline) {
		if !a.present() {
			break
		}
		time.Sleep(300 * time.Millisecond)
	}
	var lastErr error
	for i := 0; i < 80; i++ {
		if _, err := a.vm.qmp.Execute("blockdev-del", map[string]any{"node-name": a.node}); err == nil {
			return nil
		} else {
			lastErr = err
		}
		time.Sleep(300 * time.Millisecond)
	}
	return fmt.Errorf("blockdev-del %s failed: %v", a.node, lastErr)
}
