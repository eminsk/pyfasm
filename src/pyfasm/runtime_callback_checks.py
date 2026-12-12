"""Generate checked callback adapters for the portable x86-64 runtime."""
import re


def add_checked_list_repr_runtime(assembly: str) -> str:
    """Clone list stringification with generated-callback status propagation."""
    label = "_pyfasm_list_to_str_with"
    start = re.search(rf"(?m)^{re.escape(label)}:\s*\r?$", assembly)
    if not start:
        return assembly
    next_label = re.search(r"(?m)^_[A-Za-z][A-Za-z0-9_]*:\s*\r?$", assembly[start.end():])
    end = start.end() + next_label.start() if next_label else len(assembly)
    body = assembly[start.start():end]
    body = body.replace(f"{label}:", f"{label}_checked:", 1)
    body = re.sub(
        r"(?m)^(\s*)call\s+r14\s*(\r?\n)",
        lambda match: (
            f"{match.group(0)}{match.group(1)}test    edx, edx{match.group(2)}"
            f"{match.group(1)}jnz     .ltsw_ret{match.group(2)}"
        ),
        body,
    )
    return assembly + "\n" + body
