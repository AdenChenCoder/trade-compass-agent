"""One-shot macOS worker. Start only with the current interpreter's -ISB flags."""


def main():
    # Load the standard library before disabling filesystem access.
    import ctypes
    import json
    import resource
    import sys
    import bisect, collections, csv, datetime, decimal, fractions, functools, heapq  # noqa: F401
    import io, itertools, math, operator, random, re, statistics  # noqa: F401

    if sys.platform != "darwin" or not sys.flags.isolated or not sys.flags.no_site:
        raise SystemExit(78)
    resource.setrlimit(resource.RLIMIT_CPU, (12, 14))
    resource.setrlimit(resource.RLIMIT_FSIZE, (65536, 65536))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    lib = ctypes.CDLL("/usr/lib/libsandbox.dylib")
    error = ctypes.c_char_p()
    if lib.sandbox_init(b"(version 1)(deny default)", 0, ctypes.byref(error)):
        raise SystemExit(78)
    request = json.load(sys.stdin)
    exec(compile(request["code"], "study.py", "exec"),
         {"__name__": "__main__", "data": request["data"], "evidence": request["evidence"]})


if __name__ == "__main__":
    main()
