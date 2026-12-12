"""Per-thread active exception context, independent of pending error returns."""


def get_context_x64_data() -> str:
    return '\n    align 4\n    _pyfasm_context_tls_index dd -1\n'


def get_context_x64_code() -> str:
    return r"""
_pyfasm_context_get:
    pushfq
    push rbp
    mov rbp, rsp
    and rsp, -16
    sub rsp, 208
    mov qword [rsp + 192], 0
    jmp _pyfasm_context_access
_pyfasm_context_set:
    pushfq
    push rbp
    mov rbp, rsp
    and rsp, -16
    sub rsp, 208
    mov qword [rsp + 192], 1
_pyfasm_context_access:
    ; Preserve arguments, pending error/result, scalar/SIMD operands and last error.
    mov [rsp + 32], rax
    mov [rsp + 40], rcx
    mov [rsp + 48], rdx
    mov [rsp + 56], r8
    mov [rsp + 64], r9
    mov [rsp + 72], r10
    mov [rsp + 80], r11
    movdqu [rsp + 96], xmm0
    movdqu [rsp + 112], xmm1
    movdqu [rsp + 128], xmm2
    movdqu [rsp + 144], xmm3
    movdqu [rsp + 160], xmm4
    movdqu [rsp + 176], xmm5
    call [GetLastError]
    mov [rsp + 88], eax
    mov ecx, [_pyfasm_context_tls_index]
    cmp ecx, -1
    jne .ready
    call [TlsAlloc]
    cmp eax, -1
    je .failed
    mov ecx, eax
    mov eax, -1
    lock cmpxchg [_pyfasm_context_tls_index], ecx
    je .ready
    ; Another thread won initialization. Release only this unused slot.
    call [TlsFree]
    mov ecx, [_pyfasm_context_tls_index]
.ready:
    cmp qword [rsp + 192], 0
    jne .set
    call [TlsGetValue]
    mov [rsp + 80], rax ; return inherited pointer in R11 only
    jmp .restore
.set:
    mov rdx, [rsp + 80]
    call [TlsSetValue]
    test eax, eax
    jz .failed
.restore:
    mov ecx, [rsp + 88]
    call [SetLastError]
    movdqu xmm0, [rsp + 96]
    movdqu xmm1, [rsp + 112]
    movdqu xmm2, [rsp + 128]
    movdqu xmm3, [rsp + 144]
    movdqu xmm4, [rsp + 160]
    movdqu xmm5, [rsp + 176]
    mov rax, [rsp + 32]
    mov rcx, [rsp + 40]
    mov rdx, [rsp + 48]
    mov r8, [rsp + 56]
    mov r9, [rsp + 64]
    mov r10, [rsp + 72]
    mov r11, [rsp + 80]
    mov rsp, rbp
    pop rbp
    popfq
    ret
.failed:
    mov ecx, 1
    call [ExitProcess]
    ud2

_pyfasm_checked_thread_start:
    ; RCX = process-lifetime [function, parameter] record.
    push rbp
    mov rbp, rsp
    and rsp, -16
    sub rsp, 32
    mov r10, [rcx]
    mov rcx, [rcx + 8]
    call r10
    test edx, edx
    jnz _pyfasm_unhandled_native_exception
    mov rsp, rbp
    pop rbp
    ret
"""
