// Real definitions for symbols the WEB link would otherwise leave undefined.
//
// rb3-web links with -Wl,--allow-undefined + -sERROR_ON_UNDEFINED_SYMBOLS=0, so
// an undefined function becomes a JS import that rb3_pre.js answers with a stub
// returning 0. rb3-native covers the same symbols with the weak trampolines in
// the x86 .s stub files, which cannot assemble under emcc. Where the native .s
// carries a REAL body (not a no-op), the web needs the same body here, or the
// browser silently runs a different program from the desktop.
//
// Web-only: this file is in RB3_WEB_SHIMS (native/CMakeLists.txt) and nowhere
// else.

#include "os/Endian.h"

// EndianSwapEq<int>(int&): the matched definition lives in os/AsyncFile.cpp,
// which both native targets exclude (_FORK_EXCLUDE_REGEX_ASYNC). rb3-native
// gives it a real in-place 4-byte byteswap in dta_link_stubs.s
// (__rb3_endian_swap_eq_int); this is the same body as AsyncFile.cpp's.
template <>
void EndianSwapEq(int &i) {
    EndianSwapEq((unsigned int &)i);
}
