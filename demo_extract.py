import sys
from pipeline.extract import extract_text

print(extract_text(sys.argv[1]))   # sys.argv[1] = the first thing you type after the script name