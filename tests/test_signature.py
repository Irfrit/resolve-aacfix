"""Unit tests for the signature engine.

These cover the safety contract rather than the patch logic: the patcher writes
to a 653 MB binary inside a working Resolve install, so "found exactly one site,
and it disassembles to what we expect" is the only thing standing between a
correct patch and a corrupted install.  A signature that silently matched twice,
or matched the wrong thing, would be the worst possible failure -- hence the
0-hit and >1-hit cases are tested explicitly.

Run: python -m pytest tests/   (PYTHONPATH=.:vendor/pylibs)
"""
import pytest

from aacpatch.signature import Signature, parse_pattern, _find_all_masked


class FakeElfMap:
    """Minimal ElfMap stand-in: one exec range covering the whole buffer."""

    def __init__(self, size, base=0x400000, off=0):
        self._r = [(off, size, base + off)]
        self._base, self._off = base, off

    def exec_ranges(self):
        return self._r

    def ro_ranges(self):
        return []

    def off_to_va(self, o):
        return self._base + o


# --- parse_pattern -------------------------------------------------------

def test_parse_pattern_fixed_and_wildcard():
    pat, mask = parse_pattern("de ad ?? ef")
    assert pat == b"\xde\xad\x00\xef"
    assert mask == b"\xff\xff\x00\xff"


@pytest.mark.parametrize("wild", ["??", "XX", "xx"])
def test_parse_pattern_wildcard_spellings(wild):
    _, mask = parse_pattern(f"01 {wild} 02")
    assert mask == b"\xff\x00\xff"


def test_parse_pattern_rejects_garbage():
    with pytest.raises(ValueError):
        parse_pattern("de ad zz")


# --- the masked search ---------------------------------------------------

def test_find_all_masked_finds_every_hit():
    pat, mask = parse_pattern("aa ?? cc")
    buf = b"\x00\xaa\x01\xcc\x00\xaa\x99\xcc\x00"
    assert list(_find_all_masked(buf, pat, mask, 0)) == [1, 5]


def test_find_all_masked_anchors_on_the_longest_fixed_run():
    # The engine picks the longest run of fixed bytes to scan for.  If it
    # anchored on a single byte instead, a 653 MB scan would be unusably slow --
    # and, more subtly, a pattern that begins with a wildcard would be skipped
    # near the start of the buffer.
    pat, mask = parse_pattern("?? 11 22 33 44 ??")
    buf = b"\x99\x11\x22\x33\x44\x99" + b"\x00" * 16
    assert list(_find_all_masked(buf, pat, mask, 0)) == [0]


def test_find_all_masked_requires_a_fixed_anchor():
    pat, mask = parse_pattern("?? ?? ??")
    with pytest.raises(ValueError):
        list(_find_all_masked(b"\x00" * 8, pat, mask, 0))


# --- Signature.locate: the safety contract -------------------------------

def _sig(pattern, **kw):
    return Signature(name="t", pattern=pattern, **kw)


def test_locate_returns_the_single_hit():
    buf = b"\x00" * 32 + b"\xde\xad\xbe\xef" + b"\x00" * 32
    assert _sig("de ad be ef").locate(buf, FakeElfMap(len(buf))) == 32


def test_locate_refuses_when_absent():
    buf = b"\x00" * 64
    with pytest.raises(LookupError, match="not found"):
        _sig("de ad be ef").locate(buf, FakeElfMap(len(buf)))


def test_locate_refuses_when_ambiguous():
    # Two matches must be an error, never "take the first".  A build where a
    # signature became ambiguous is exactly a build we do not understand.
    buf = b"\xde\xad\xbe\xef" + b"\x00" * 16 + b"\xde\xad\xbe\xef"
    with pytest.raises(LookupError, match="ambiguous"):
        _sig("de ad be ef").locate(buf, FakeElfMap(len(buf)))


def test_locate_only_searches_the_declared_segment_class():
    # A code signature must not match identical bytes sitting in rodata.
    buf = b"\xde\xad\xbe\xef" + b"\x00" * 16
    em = FakeElfMap(len(buf))
    em._r = []                       # no executable ranges at all
    with pytest.raises(LookupError):
        _sig("de ad be ef", where="exec").locate(buf, em)


def test_equal_length_edit_is_enforced():
    # An in-place edit of a different length would shift every following byte.
    with pytest.raises(ValueError, match="length"):
        Signature(name="t", pattern="90", orig=b"\x01\x02", new=b"\x03")


# --- gate1_dispatch register flexibility (Resolve 21.0-21.1 vs 21.2.1) ---

def _gate1_sig():
    from aacpatch.sites import SIGNATURES
    return next(s for s in SIGNATURES if s.name == "gate1_dispatch")


@pytest.mark.parametrize("modrm,expected_reg", [
    (0xff, "r15"),   # Resolve 21.0 - 21.1: cmp r15d, '.mp3'
    (0xfc, "r12"),   # Resolve 21.2.1:      cmp r12d, '.mp3'
    (0xf8, "r8"),
])
def test_gate1_accepts_any_r8_r15_register(modrm, expected_reg):
    from capstone import Cs, CS_ARCH_X86, CS_MODE_64
    from aacpatch.additive import build_patch_args

    # cmp r{8..15}d, 0x2e6d7033 ; je +0x105
    code = bytes([0x41, 0x81, modrm]) + b"\x33\x70\x6d\x2e\x0f\x84\x05\x01\x00\x00"
    em = FakeElfMap(len(code))
    sig = _gate1_sig()
    off = sig.locate(code, em)
    assert off == 0
    cs = Cs(CS_ARCH_X86, CS_MODE_64)
    assert sig.verify(cs, off, em, code)

    args = build_patch_args({
        "g1_site": 0x400000, "g1_reg": expected_reg, "g1_target": 0x400112,
        "a_site": 0x400200, "fetch": 0x400220,
        "b_site": 0x400300, "copy": 0x400320,
        "after_call": 0x400400, "insert": 0x400420,
    })
    assert f"redirect({expected_reg}," in args[3]


def test_gate1_rejects_non_cmp_modrm():
    # 41 81 c0 = add r8d, 0x2e6d7033 (matches byte pattern, must fail verifier)
    code = bytes([0x41, 0x81, 0xc0]) + b"\x33\x70\x6d\x2e\x0f\x84\x05\x01\x00\x00"
    em = FakeElfMap(len(code))
    sig = _gate1_sig()
    with pytest.raises(LookupError, match="verification"):
        sig.locate(code, em)
