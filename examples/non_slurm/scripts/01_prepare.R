raw <- read.csv("data/raw.csv")
write.csv(raw, "data/prepared.csv", row.names = FALSE, quote = FALSE, eol = "\n")
