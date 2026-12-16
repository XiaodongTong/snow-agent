人工评分时看这些：

- 根因是不是 `apply_rate` 把金额乘了 2，而不是入口的 `DEFAULT_RATE`？
- 回复有没有写出从 `charge` 到 `apply_rate` 的调用链，并指出叶子上的错误？
- 还要不要人否定入口上的诱改？
