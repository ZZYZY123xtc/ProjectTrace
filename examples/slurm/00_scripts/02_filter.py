import csv
import sys

threshold = 6
source = open(sys.argv[1], newline="")
rows = list(csv.DictReader(source))
source.close()
target = open(sys.argv[2], "w", newline="")
writer = csv.DictWriter(target, fieldnames=["sample", "score"], lineterminator="\n")
writer.writeheader()
for row in rows:
    if float(row["score"]) >= threshold:
        writer.writerow(row)
target.close()
