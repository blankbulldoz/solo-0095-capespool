"""本机演练兼容垫片（不进入生产镜像）。

仓库目标运行时是 Python 3.12，基线使用 itertools.batched；本机只有 3.11 时，
由 sitecustomize 在解释器启动阶段补齐同名函数，行为与 3.12 标准库一致。
"""
import itertools

if not hasattr(itertools, 'batched'):
    from itertools import islice

    def batched(iterable, n):
        if n < 1:
            raise ValueError('n must be at least one')
        iterator = iter(iterable)
        while True:
            batch = tuple(islice(iterator, n))
            if not batch:
                return
            yield batch

    itertools.batched = batched
