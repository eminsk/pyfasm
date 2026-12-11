"""Dynamic Rect attributes for the native Pygame adapter's tagged layout."""

SCALARS = {
    "x": (48, None, 0), "left": (48, None, 0),
    "y": (56, None, 0), "top": (56, None, 0),
    "w": (64, None, 0), "width": (64, None, 0),
    "h": (72, None, 0), "height": (72, None, 0),
    "right": (48, 64, 0), "bottom": (56, 72, 0),
    "centerx": (48, 64, 1), "centery": (56, 72, 1),
}
POINTS = {
    "topleft": (0, 0), "topright": (2, 0),
    "bottomleft": (0, 2), "bottomright": (2, 2),
    "center": (1, 1), "midtop": (1, 0), "midbottom": (1, 2),
    "midleft": (0, 1), "midright": (2, 1), "size": (0, 0),
}


def rect_attribute_data() -> str:
    return '\n'.join(f"_pyfasm_pg_attr_{name} db '{name}', 0" for name in (*SCALARS, *POINTS))


def rect_attribute_code() -> str:
    sections = []
    for setter in (False, True):
        operation = 'setattr' if setter else 'getattr'
        lines = [f'_pyfasm_pg_rect_{operation}:',
                 '    push rbp', '    mov rbp, rsp', '    push r12', '    push r13',
                 '    push r14', '    sub rsp, 40', '    and rsp, -16',
                 '    mov r12, rcx', '    mov r13, rdx', '    mov r14, r8',
                 '    cmp r12, 65536', '    jb .fallback',
                 '    mov rax, 5059465245435421h', '    cmp [r12], rax', '    jne .fallback']
        for name in (*SCALARS, *POINTS):
            lines += ['    mov rcx, r13', f'    lea rdx, [_pyfasm_pg_attr_{name}]',
                      '    call _pyfasm_str_cmp', '    test eax, eax', f'    jnz .{name}']
        lines += ['    jmp .fallback']
        for name, (offset, dimension, shift) in SCALARS.items():
            lines += [f'.{name}:', '    mov rax, r14' if setter else f'    mov rax, [r12 + {offset}]']
            if dimension:
                lines += [f'    mov rdx, [r12 + {dimension}]']
                if shift:
                    lines += ['    sar rdx, 1']
                lines += ['    sub rax, rdx' if setter else '    add rax, rdx']
            if setter:
                lines += [f'    mov [r12 + {offset}], rax', '    xor eax, eax']
            lines += ['    jmp .done']
        for name, factors in POINTS.items():
            lines += [f'.{name}:']
            if setter:
                lines += ['    cmp r14, 65536', '    jb .fallback',
                          '    cmp qword [r14], 2', '    jne .fallback']
            else:
                lines += ['    mov ecx, 24', '    call _pyfasm_alloc', '    mov qword [rax], 2']
            for index, factor in enumerate(factors):
                offset = (64 if name == 'size' else 48) + index * 8
                lines += [f'    mov r9, [r14 + {8 + index * 8}]' if setter else f'    mov r9, [r12 + {offset}]']
                if factor:
                    lines += [f'    mov rdx, [r12 + {64 + index * 8}]']
                    if factor == 1:
                        lines += ['    sar rdx, 1']
                    lines += ['    sub r9, rdx' if setter else '    add r9, rdx']
                lines += [f'    mov [r12 + {offset}], r9' if setter else f'    mov [rax + {8 + index * 8}], r9']
            if setter:
                lines += ['    xor eax, eax']
            lines += ['    jmp .done']
        lines += ['.fallback:', '    mov rcx, r12', '    mov rdx, r13', '    mov r8, r14',
                  f'    call _pyfasm_{operation}', '.done:', '    lea rsp, [rbp - 24]',
                  '    pop r14', '    pop r13', '    pop r12', '    mov rsp, rbp', '    pop rbp', '    ret']
        sections.append('\n'.join(lines))
    return '\n\n'.join(sections)
