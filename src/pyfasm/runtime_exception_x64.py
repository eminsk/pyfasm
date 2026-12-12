"""Windows scalar payload helpers. Tags: None=0, int64=1, bool=2, str=3.

These are ordinary runtime calls, not generated functions using EDX status.
All box/tuple pointers come from codegen; no pointer-shape type guesses occur.
"""


def get_exception_x64_code() -> str:
    return r"""
_pyfasm_exception_arg_str:
    xor edx, edx
    jmp _pyfasm_exception_arg_text
_pyfasm_exception_arg_repr:
    mov edx, 1
_pyfasm_exception_arg_text:
    ; RCX = box, EDX = repr flag. Tail calls retain the caller's shadow space.
    mov r8, [rcx]
    mov rcx, [rcx + 8]
    cmp r8, 3
    je .string
    cmp r8, 1
    je _pyfasm_int_to_str
    cmp r8, 2
    je _pyfasm_bool_to_str
    lea rax, [none_str]
    ret
.string:
    test edx, edx
    jnz _pyfasm_str_to_repr
    mov rax, rcx
    ret

_pyfasm_exception_arg_bool:
    mov r8, [rcx]
    mov rax, [rcx + 8]
    test r8, r8
    jz .false
    cmp r8, 3
    jne .number
    cmp byte [rax], 0
    setne al
    movzx eax, al
    ret
.number:
    test rax, rax
    setne al
    movzx eax, al
    ret
.false:
    xor eax, eax
    ret

_pyfasm_exception_arg_equal:
    ; RCX/RDX = boxes; bool participates in integer equality.
    mov r8, [rcx]
    mov r9, [rdx]
    cmp r8, 2
    jne .right
    mov r8d, 1
.right:
    cmp r9, 2
    jne .tags
    mov r9d, 1
.tags:
    cmp r8, r9
    jne .false
    test r8, r8
    jz .true
    cmp r8, 3
    je .strings
    mov rax, [rcx + 8]
    cmp rax, [rdx + 8]
    sete al
    movzx eax, al
    ret
.strings:
    mov rcx, [rcx + 8]
    mov rdx, [rdx + 8]
    jmp _pyfasm_str_cmp
.true:
    mov eax, 1
    ret
.false:
    xor eax, eax
    ret

_pyfasm_exception_arg_identity:
    ; Codegen permits identity only against None/bool singleton operands.
    mov r8, [rcx]
    cmp r8, [rdx]
    jne .false
    mov rax, [rcx + 8]
    cmp rax, [rdx + 8]
    sete al
    movzx eax, al
    ret
.false:
    xor eax, eax
    ret

_pyfasm_exception_args_text:
    ; Args retain the ordinary tuple pointer layout, with boxed elements.
    lea rdx, [_pyfasm_exception_arg_repr]
    jmp _pyfasm_tuple_to_str_with
_pyfasm_exception_args_print:
    push rbp
    mov rbp, rsp
    and rsp, -16
    sub rsp, 32
    call _pyfasm_exception_args_text
    mov rcx, rax
    call _pyfasm_print_str
    mov rsp, rbp
    pop rbp
    ret

_pyfasm_exception_payload_text:
    ; RCX = exception, EDX = repr. Zero/single/multiple args follow BaseException.
    test edx, edx
    jnz .args
    cmp qword [rcx], 16 ; OSError family reserves a boxed-field trailer.
    jb .args
    cmp qword [rcx], 18
    ja .args
    mov rax, [rcx + 16]
    imul rax, 24
    lea rdx, [rcx + rax + 24]
    cmp qword [rdx + 80], 0
    jne _pyfasm_os_error_text
    xor edx, edx
.args:
    lea r8, [rcx + 16]
    mov rax, [r8]
    test rax, rax
    jz .empty
    cmp rax, 1
    jne .tuple
    test edx, edx
    jnz .single_repr
    cmp qword [rcx], 10 ; KeyError renders a single argument with repr.
    je .single_repr
    mov rcx, [r8 + 8]
    jmp _pyfasm_exception_arg_str
.single_repr:
    mov rcx, [r8 + 8]
    jmp _pyfasm_exception_arg_repr
.tuple:
    mov rcx, r8
    jmp _pyfasm_exception_args_text
.empty:
    lea rax, [lparen_str + 1] ; null byte after '('
    ret

_pyfasm_os_error_text:
    ; RDX = boxed-field trailer. No foreign calls or process-global error state.
    push rbp
    mov rbp, rsp
    and rsp, -16
    sub rsp, 64
    mov [rsp + 32], rdx
    mov rcx, rdx
    call _pyfasm_exception_arg_str
    mov rdx, rax
    lea rcx, [_pyfasm_os_errno_prefix]
    call _pyfasm_str_concat
    mov rcx, rax
    lea rdx, [_pyfasm_os_errno_suffix]
    call _pyfasm_str_concat
    mov [rsp + 40], rax
    mov rcx, [rsp + 32]
    add rcx, 16
    call _pyfasm_exception_arg_str
    mov rdx, rax
    mov rcx, [rsp + 40]
    call _pyfasm_str_concat
    mov [rsp + 40], rax
    mov r10, [rsp + 32]
    cmp qword [r10 + 32], 0
    je .done
    mov rcx, rax
    lea rdx, [colon_sp_str]
    call _pyfasm_str_concat
    mov [rsp + 40], rax
    mov rcx, [rsp + 32]
    add rcx, 32
    call _pyfasm_exception_arg_repr
    mov rdx, rax
    mov rcx, [rsp + 40]
    call _pyfasm_str_concat
.done:
    mov rsp, rbp
    pop rbp
    ret

_pyfasm_os_errno_prefix db '[Errno ', 0
_pyfasm_os_errno_suffix db '] ', 0
"""
