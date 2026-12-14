"""Generate checked callback adapters and recovery policies for the portable x86-64 runtime."""
import re
from typing import Tuple

VALID_CALLBACK_POLICIES: Tuple[str, ...] = ("terminal", "report")

_HTTP_500_BODY = b'{"detail":"Internal Server Error"}'
_HTTP_500_RESP = (
    b"HTTP/1.1 500 Internal Server Error\r\n"
    b"Content-Type: application/json\r\n"
    b"Content-Length: "
    + str(len(_HTTP_500_BODY)).encode("ascii")
    + b"\r\n"
    b"Connection: close\r\n\r\n"
    + _HTTP_500_BODY
)
_HTTP_500_DB_LINE = (
    "    szHttp500Resp   db 'HTTP/1.1 500 Internal Server Error', 13, 10, "
    "'Content-Type: application/json', 13, 10, "
    f"'Content-Length: {len(_HTTP_500_BODY)}', 13, 10, "
    "'Connection: close', 13, 10, 13, 10, "
    '\'{"detail":"Internal Server Error"}\', 0'
)


def _rewrite_label_block(
    assembly: str,
    start_label: str,
    fn,
) -> str:
    start_m = re.search(rf"(?m)^{re.escape(start_label)}:\s*\r?$", assembly)
    if not start_m:
        return assembly
    next_proc = re.search(r"(?m)^_[A-Za-z][A-Za-z0-9_]*:\s*(?:;.*)?\r?$", assembly[start_m.end():])
    block_end = start_m.end() + next_proc.start() if next_proc else len(assembly)
    block = assembly[start_m.start():block_end]
    updated = fn(block)
    return assembly[:start_m.start()] + updated + assembly[block_end:]


def apply_callback_policy(assembly: str, policy: str = "terminal") -> str:
    """Apply foreign callback error policy (``terminal`` or ``report``) to runtime assembly.

    - ``terminal`` (default): uncaught native exceptions across GUI, thread, and HTTP
      callback boundaries abort execution via ``_pyfasm_unhandled_native_exception``.
    - ``report``: GUI, thread, and HTTP callback boundaries print the exception to stderr via
      ``_pyfasm_report_callback_exception``, return safe defaults (0 / HTTP 500), and keep the
      host event loop or server alive. Top-level ``main`` uncaught exceptions still terminate.
    """
    norm = (policy or "terminal").strip().lower()
    if norm not in VALID_CALLBACK_POLICIES:
        raise ValueError(
            f"Unsupported callback policy {policy!r}; expected one of {', '.join(VALID_CALLBACK_POLICIES)}."
        )
    if norm == "terminal":
        return assembly

    nl = "\r\n" if "\r\n" in assembly else "\n"
    out = assembly

    def _rewrite_gui_cb(block: str) -> str:
        anchor = ".icb_zero:" if ".icb_zero:" in block else ".icb_noop:"
        if anchor not in block:
            return block
        rewritten = re.sub(
            r"(?m)^([ \t]*)jnz([ \t]+)_pyfasm_unhandled_native_exception\b",
            r"\1jnz\2.icb_report_err",
            block,
        )
        if rewritten == block or ".icb_report_err:" in rewritten:
            return rewritten
        return rewritten.replace(
            anchor,
            f".icb_report_err:{nl}    call    _pyfasm_report_callback_exception{nl}{anchor}",
            1,
        )

    out = _rewrite_label_block(out, "_pyfasm_invoke_cb", _rewrite_gui_cb)

    def _rewrite_thread_cb(block: str) -> str:
        return re.sub(
            r"(?m)^([ \t]*)jnz([ \t]+)_pyfasm_unhandled_native_exception\b",
            (
                rf"\1jz\2.cts_ok{nl}"
                rf"\1call    _pyfasm_report_callback_exception{nl}"
                rf".cts_ok:"
            ),
            block,
        )

    out = _rewrite_label_block(out, "_pyfasm_checked_thread_start", _rewrite_thread_cb)

    if "szHttp404Resp" in out and "szHttp500Resp" not in out:
        out = re.sub(
            r"(?m)^([ \t]*szHttp404Resp\s+db\b[^\r\n]*\r?\n)",
            rf"\1{_HTTP_500_DB_LINE}{nl}",
            out,
            count=1,
        )

    if ".hhc_call_handler:" in out:

        def _rewrite_http_cb(block: str) -> str:
            if ".hhc_send_404:" not in block:
                return block
            rewritten = re.sub(
                r"(?m)^([ \t]*)jnz([ \t]+)_pyfasm_unhandled_native_exception\b",
                r"\1jnz\2.hhc_report_err",
                block,
            )
            if rewritten == block or ".hhc_report_err:" in rewritten:
                return rewritten
            rep_blk = (
                f".hhc_report_err:{nl}"
                f"    call    _pyfasm_report_callback_exception{nl}"
                f"    mov     rcx, rbx{nl}"
                f"    lea     rdx, [szHttp500Resp]{nl}"
                f"    mov     r8d, {len(_HTTP_500_RESP)}{nl}"
                f"    call    _pyfasm_http_send_all{nl}"
                f"    jmp     .hhc_close{nl}"
                f"{nl}"
                f".hhc_send_404:"
            )
            return rewritten.replace(".hhc_send_404:", rep_blk, 1)

        out = _rewrite_label_block(out, "_pyfasm_http_handle_client", _rewrite_http_cb)
        if ".hhc_report_err:" not in out:
            out = _rewrite_label_block(out, ".hhc_call_handler", _rewrite_http_cb)

    return out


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
