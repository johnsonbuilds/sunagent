# 历史 harness（归档）

这里存放的是历史 harness，包括 `tb-*`、`code-*`、`meta-*`、`common-*`，
以及被 `coding-v3` / `general-v3` / `readonly-v2` 取代的
`coding-v1`、`coding-v2`、`general-v1`、`general-v2`、`readonly-v1`、`terminal-v1`。

**这些文件是历史记录，不再使用，不再更新，仅作归档。**

当前代码不再读取它们；`harnesses/` 下的 `coding-v3`、`general-v3`、`readonly-v2`
才是运行时 harness。active harness 的 `parent` 仍指向这里的文件，用于保留派生关系。
