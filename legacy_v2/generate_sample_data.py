"""Rebuild the reproducible example CSVs using today's calendar date."""
from pathlib import Path
from datetime import date
from stockpilot.synthetic import export_demo

if __name__ == '__main__':
    files = export_demo(Path(__file__).resolve().parent/'sample_data',date.today())
    for label,path in files.items():
        print(label, path)
