# 受信任的解析辅助程序。stdin 是数据；不加载项目、包、启动文件或执行目标表达式。
con <- file("stdin", encoding = "UTF-8")
lines <- readLines(con, warn = FALSE)
close(con)
tree <- tryCatch(parse(text = lines, keep.source = TRUE),
                 error = function(e) quit(status = 2L))
pd <- utils::getParseData(tree)
cat("PROJECTTRACE_R_PARSE_V1\n")
if (is.null(pd)) quit(status = 0)

specs <- list(source = c(1, "file"), read.csv = c(1, "file"),
  read.table = c(1, "file"), read.delim = c(1, "file"), readRDS = c(1, "file"),
  write.csv = c(2, "file"), write.table = c(2, "file"), saveRDS = c(2, "file"),
  save = c(999, "file"), ggsave = c(1, "filename"), png = c(1, "filename"),
  pdf = c(1, "file"), setwd = c(1, "dir"))
hex <- function(x) paste(sprintf("%02x", as.integer(charToRaw(enc2utf8(x)))), collapse = "")
expr_text <- function(x) paste(deparse(x, width.cutoff = 500L), collapse = " ")
argument <- function(args, position, key) {
  n <- names(args)
  if (is.null(n)) n <- rep("", length(args))
  if (key %in% n) return(args[[which(n == key)[1]]])
  unnamed <- args[n == ""]
  if (length(unnamed) >= position) unnamed[[position]] else NULL
}
literal <- function(x) if (is.character(x) && length(x) == 1L) x else ""
for (i in which(pd$token == "SYMBOL_FUNCTION_CALL")) {
  name <- pd$text[i]
  if (!name %in% names(specs)) next
  head <- pd[pd$id == pd$parent[i], ]
  call <- pd[pd$id == head$parent, ]
  if (nrow(call) != 1L) next
  node <- parse(text = utils::getParseText(pd, call$id))[[1L]]
  if (!is.call(node)) next
  args <- as.list(node)[-1L]
  spec <- specs[[name]]
  target <- argument(args, as.integer(spec[1]), spec[2])
  directory <- if (name == "ggsave") argument(args, 999L, "path") else NULL
  # 保守保留函数/控制流上下文，绝不判断分支是否执行。
  parent <- call$parent
  context <- ""
  while (parent != 0L) {
    ancestor <- pd[pd$id == parent, ]
    children <- pd[pd$parent == parent, ]
    if (any(children$token %in% c("FUNCTION", "IF", "FOR", "WHILE", "REPEAT"))) context <- "conditional"
    parent <- ancestor$parent
  }
  fields <- c(name, expr_text(target), literal(target), literal(directory),
              if (is.null(directory)) "" else expr_text(directory), context)
  cat(call$line1, paste(vapply(fields, hex, ""), collapse = "\t"), sep = "\t")
  cat("\n")
}
