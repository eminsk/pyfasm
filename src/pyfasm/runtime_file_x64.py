"""Windows path conversion shared by console and GUI native file opening."""


def get_file_x64_code() -> str:
    return r"""
_pyfasm_file_path_wide:
    ; RCX = UTF-8 filename -> RAX = private UTF-16 buffer (zero on failure).
    ; Both conversions include the NUL; no fixed buffer or global path state.
    push rbp
    mov rbp, rsp
    and rsp, -16
    sub rsp, 64
    mov [rsp + 48], rcx
    mov r8, rcx
    mov ecx, 65001
    mov edx, 8 ; MB_ERR_INVALID_CHARS
    mov r9d, -1
    mov qword [rsp + 32], 0
    mov qword [rsp + 40], 0
    call [MultiByteToWideChar]
    test eax, eax
    jz .done
    mov [rsp + 56], rax
    lea rcx, [rax * 2]
    call _pyfasm_alloc
    mov [rsp + 32], rax
    mov r10, [rsp + 56]
    mov [rsp + 40], r10
    mov r8, [rsp + 48]
    mov ecx, 65001
    mov edx, 8
    mov r9d, -1
    call [MultiByteToWideChar]
    test eax, eax
    jz .done
    mov rax, [rsp + 32]
.done:
    mov rsp, rbp
    pop rbp
    ret
"""
