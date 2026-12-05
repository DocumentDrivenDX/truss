// SPDX-License-Identifier: MIT OR Apache-2.0

package truss

/*
#cgo CFLAGS: -I${SRCDIR}/../../.weft/crates/weft-ffi/include
#cgo LDFLAGS: ${SRCDIR}/../../.weft/target/release/libweft_ffi.a
#cgo linux LDFLAGS: -ldl -lpthread -lm
#cgo darwin LDFLAGS: -framework CoreFoundation -framework Security
#include <stdlib.h>
#include "weft.h"
*/
import "C"

import "unsafe"

// weftCall invokes a Weft operation through the C ABI. JSON in, JSON out.
func weftCall(name string, input []byte) []byte {
	cName := C.CString(name)
	defer C.free(unsafe.Pointer(cName))
	cInput := C.CString(string(input))
	defer C.free(unsafe.Pointer(cInput))
	output := C.weft_call(cName, cInput)
	defer C.weft_free(output)
	return []byte(C.GoString(output))
}

// WeftProtocol reports the truss-host protocol of the linked Weft build.
func WeftProtocol() string {
	return C.GoString(C.weft_truss_host_protocol())
}
