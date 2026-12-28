selected <- read.csv("results/selected.csv")
write.csv(summary(selected), "results/summary.csv", row.names = FALSE)
if (interactive()) source(extra_script)
