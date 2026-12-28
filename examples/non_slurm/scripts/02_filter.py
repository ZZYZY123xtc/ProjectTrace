import csv

source = open("data/prepared.csv", newline="")
rows = list(csv.DictReader(source))
source.close()
selected = [row for row in rows if float(row["score"]) >= 4]
target = open("results/selected.csv", "w", newline="")
writer = csv.DictWriter(target, fieldnames=["sample", "score"], lineterminator="\n")
writer.writeheader()
writer.writerows(selected)
target.close()
