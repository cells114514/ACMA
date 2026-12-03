"""测试包标记：允许 `python -m unittest tests.<module>.<Class>.<test>` 精确点名运行。

各用例仍以 `tests` 为顶层目录，`ROOT = Path(__file__).resolve().parents[1]` 不变；
`python -m unittest discover -s tests -v` 与 `-s tests -t .` 两种入口都可继续使用。
"""
