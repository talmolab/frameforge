"""Zero-dependency terminal QR code renderer (ISO/IEC 18004 Versions 1-4, ECC-L).

Packs 2 QR rows per terminal line using Unicode half-blocks so setup/calibration
URLs print compactly (~15 lines tall) and scan cleanly from phone/tablet cameras.
"""

from __future__ import annotations

# (version, size, data_codewords, ec_codewords, alignment_centers) for ECC Level L (single block)
_QR_V_L = (
    (1, 21, 19, 7, ()),
    (2, 25, 34, 10, (6, 18)),
    (3, 29, 55, 15, (6, 22)),
    (4, 33, 80, 20, (6, 26)),
)

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    return 0 if (a == 0 or b == 0) else _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    poly = [1]
    for i in range(ec_len):
        nxt = [0] * (len(poly) + 1)
        factor = _GF_EXP[i]
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, factor)
        poly = nxt
    rem = [0] * ec_len
    for byte in data:
        factor = byte ^ rem.pop(0)
        rem.append(0)
        if factor:
            for j in range(ec_len):
                rem[j] ^= _gf_mul(poly[j + 1], factor)
    return rem


def encode_qr_matrix(text: str) -> list[list[int]]:
    """Encode an ASCII/UTF-8 string (up to 78 bytes) into a QR matrix (1=black, 0=white)."""
    payload = text.encode("utf-8")
    spec = None
    for cand in _QR_V_L:
        if len(payload) + 2 <= cand[2]:
            spec = cand
            break
    if spec is None:
        raise ValueError(f"text too long for terminal QR ({len(payload)} > 78 bytes)")

    _, n, data_cw, ec_cw, align = spec
    bits: list[int] = []

    def push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(payload), 8)
    for b in payload:
        push(b, 8)
    max_bits = data_cw * 8
    for _ in range(min(4, max_bits - len(bits))):
        bits.append(0)
    while len(bits) % 8:
        bits.append(0)
    pad = (0xEC, 0x11)
    pad_i = 0
    while len(bits) < max_bits:
        push(pad[pad_i & 1], 8)
        pad_i += 1

    codewords = [
        int("".join(str(b) for b in bits[i:i + 8]), 2)
        for i in range(0, len(bits), 8)
    ]
    full_bytes = codewords + _rs_remainder(codewords, ec_cw)

    grid = [[-1] * n for _ in range(n)]
    is_func = [[False] * n for _ in range(n)]

    def set_func(r: int, c: int, val: int) -> None:
        if 0 <= r < n and 0 <= c < n:
            grid[r][c] = val
            is_func[r][c] = True

    def draw_finder(cr: int, cc: int) -> None:
        for dr in range(-4, 5):
            for dc in range(-4, 5):
                dist = max(abs(dr), abs(dc))
                set_func(cr + dr, cc + dc, 1 if (dist != 2 and dist != 4) else 0)

    draw_finder(3, 3)
    draw_finder(3, n - 4)
    draw_finder(n - 4, 3)

    for r in align:
        for c in align:
            if is_func[r][c]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    set_func(r + dr, c + dc, 1 if max(abs(dr), abs(dc)) != 1 else 0)

    for i in range(8, n - 8):
        set_func(6, i, 1 if i % 2 == 0 else 0)
        set_func(i, 6, 1 if i % 2 == 0 else 0)

    for i in range(9):
        if not is_func[8][i]:
            set_func(8, i, 0)
        if not is_func[i][8]:
            set_func(i, 8, 0)
    for i in range(8):
        set_func(8, n - 1 - i, 0)
        set_func(n - 1 - i, 8, 0)
    set_func(n - 8, 8, 1)

    bit_idx = 0
    total_bits = len(full_bytes) * 8
    right = n - 1
    while right >= 1:
        if right == 6:
            right = 5
        upward = ((right + 1) & 2) == 0
        for vert in range(n):
            r = (n - 1 - vert) if upward else vert
            for j in range(2):
                c = right - j
                if not is_func[r][c]:
                    bit = (full_bytes[bit_idx >> 3] >> (7 - (bit_idx & 7))) & 1 if bit_idx < total_bits else 0
                    grid[r][c] = bit
                    bit_idx += 1
        right -= 2

    # Mask 0: (r + c) % 2 == 0; ECC Level L format indicator = 01 -> data = (0b01 << 3) | 0
    for r in range(n):
        for c in range(n):
            if not is_func[r][c] and (r + c) % 2 == 0:
                grid[r][c] ^= 1

    fmt_data = (0b01 << 3) | 0
    rem = fmt_data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    fb = ((fmt_data << 10) | rem) ^ 0x5412

    for i in range(6):
        grid[8][i] = (fb >> (14 - i)) & 1
    grid[8][7] = (fb >> 8) & 1
    grid[8][8] = (fb >> 7) & 1
    grid[7][8] = (fb >> 6) & 1
    for i in range(9, 15):
        grid[14 - i][8] = (fb >> (14 - i)) & 1
    for i in range(8):
        grid[8][n - 1 - i] = (fb >> i) & 1
    for i in range(7):
        grid[n - 1 - i][8] = (fb >> (14 - i)) & 1

    return grid


def render_terminal_qr(text: str, *, quiet: int = 2, ansi: bool = True, half_blocks: bool = False) -> str:
    """Render a scannable QR code for baremetal Linux consoles (tty1) and SSH terminals.

    By default uses pure ASCII spaces with standard 8-color ANSI backgrounds
    (black=40, white=47) so it works on limited VGA/framebuffer charsets with
    zero Unicode glyph dependencies. Pass ``half_blocks=True`` for compact
    Unicode half-block output on full UTF-8 terminals.
    """
    mat = encode_qr_matrix(text)
    n = len(mat)
    w = n + 2 * quiet
    padded = [[0] * w for _ in range(quiet)]
    for row in mat:
        padded.append([0] * quiet + row + [0] * quiet)
    padded.extend([[0] * w for _ in range(quiet)])

    if not half_blocks:
        black = "\033[40m  " if ansi else "##"
        white = "\033[47m  " if ansi else "  "
        reset = "\033[0m" if ansi else ""
        lines = []
        for row in padded:
            parts: list[str] = []
            prev = None
            for cell in row:
                if ansi:
                    if cell != prev:
                        parts.append("\033[40m" if cell else "\033[47m")
                        prev = cell
                    parts.append("  ")
                else:
                    parts.append(black if cell else white)
            lines.append("".join(parts) + reset)
        return "\n".join(lines)

    if len(padded) % 2 == 1:
        padded.append([0] * w)

    # Half-block lookup for (top_black, bottom_black) when rendering black fg on white bg
    glyphs = {
        (0, 0): " ",
        (1, 0): "\u2580",  # ▀
        (0, 1): "\u2584",  # ▄
        (1, 1): "\u2588",  # █
    }
    prefix = "\033[30;47m" if ansi else ""
    suffix = "\033[0m" if ansi else ""
    lines = []
    for r in range(0, len(padded), 2):
        top, bot = padded[r], padded[r + 1]
        body = "".join(glyphs[(top[c], bot[c])] for c in range(w))
        lines.append(f"{prefix}{body}{suffix}")
    return "\n".join(lines)
