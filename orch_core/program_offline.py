# SPDX-License-Identifier: Apache-2.0
"""Run a program with socket creation disabled inside the existing L1 sandbox."""

import ctypes
import errno
import os
import sys


def main():
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.restype = None
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]

    allow = 0x7fff0000
    deny = 0x00050000 | errno.EPERM
    context = lib.seccomp_init(allow)
    if not context:
        raise RuntimeError("seccomp initialization failed")
    try:
        # L1 closes inherited descriptors. Deny both direct socket creation
        # and io_uring submission, which can create sockets without socket(2).
        for name in (b"socket", b"socketcall", b"io_uring_setup"):
            number = lib.seccomp_syscall_resolve_name(name)
            if number != -1 and lib.seccomp_rule_add(context, deny, number, 0):
                raise RuntimeError("seccomp could not install a program rule")
        if lib.seccomp_load(context):
            raise RuntimeError("seccomp could not load the program filter")
    finally:
        lib.seccomp_release(context)
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
