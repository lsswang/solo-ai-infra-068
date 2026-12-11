#!/usr/bin/env python3
"""前缀聚合内核的 ctypes 封装 (跨界边界)."""
import ctypes
import os

HERE = os.path.dirname(os.path.abspath(__file__))
_lib = ctypes.CDLL(os.path.join(HERE, "libkprefix.so"))

MAXK = 4096


class QRes(ctypes.Structure):
    _fields_ = [("code",   ctypes.c_char * 16),
                ("weight", ctypes.c_uint64),
                ("loc",    ctypes.c_char * 12),
                ("gen",    ctypes.c_uint32)]


_lib.kp_create.restype = ctypes.c_void_p
_lib.kp_create.argtypes = []
_lib.kp_free.restype = None
_lib.kp_free.argtypes = [ctypes.c_void_p]
_lib.kp_insert.restype = None
_lib.kp_insert.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                           ctypes.c_uint64, ctypes.c_char_p]
_lib.kp_deactivate.restype = None
_lib.kp_deactivate.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
_lib.kp_update.restype = None
_lib.kp_update.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint64]
_lib.kp_rebuild.restype = None
_lib.kp_rebuild.argtypes = [ctypes.c_void_p]
_lib.kp_query_dense.restype = ctypes.c_int
_lib.kp_query_dense.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                ctypes.c_int, ctypes.POINTER(QRes)]
_lib.kp_query_skip.restype = ctypes.c_int
_lib.kp_query_skip.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                               ctypes.c_int, ctypes.POINTER(QRes)]
_lib.kp_count.restype = ctypes.c_uint64
_lib.kp_count.argtypes = [ctypes.c_void_p]
_lib.kp_mem.restype = ctypes.c_uint64
_lib.kp_mem.argtypes = [ctypes.c_void_p]

QRES_SIZE = ctypes.sizeof(QRes)  # 40


def _b(s):
    return s.encode("ascii") if isinstance(s, str) else s


def _s(b):
    return b.split(b"\0", 1)[0].decode("ascii")


class Kernel:
    """双视图前缀聚合内核句柄."""

    def __init__(self):
        self.h = _lib.kp_create()
        self.buf = (QRes * MAXK)()                    # 复用结果缓冲
        self.view = memoryview(self.buf).cast("B")    # 字节视图, 供零拷贝摘要

    def close(self):
        if self.h:
            _lib.kp_free(self.h)
            self.h = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # ---- 动态操作 ----
    def insert(self, code, w, loc):
        _lib.kp_insert(self.h, _b(code), w, _b(loc))

    def deactivate(self, code):
        _lib.kp_deactivate(self.h, _b(code))

    def update(self, code, w):
        _lib.kp_update(self.h, _b(code), w)

    def rebuild(self):
        _lib.kp_rebuild(self.h)

    def count(self):
        return _lib.kp_count(self.h)

    def mem_bytes(self):
        return _lib.kp_mem(self.h)

    # ---- 检索 ----
    def query_n(self, prefix, k, view="dense"):
        """执行检索, 返回命中条数; 结果留在 self.buf (零拷贝)."""
        if k > MAXK:
            raise ValueError(f"k>{MAXK}")
        f = _lib.kp_query_dense if view == "dense" else _lib.kp_query_skip
        return f(self.h, _b(prefix), k, self.buf)

    def query(self, prefix, k, view="dense"):
        """检索并物化为 [(code, weight, loc, gen), ...]."""
        n = self.query_n(prefix, k, view)
        out = []
        for i in range(n):
            r = self.buf[i]
            out.append((_s(r.code), r.weight, _s(r.loc), r.gen))
        return out

    def top1(self, prefix, view="dense"):
        n = self.query_n(prefix, 1, view)
        if n == 0:
            return None
        r = self.buf[0]
        return (_s(r.code), r.weight, _s(r.loc), r.gen)
