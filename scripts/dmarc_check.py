#!/usr/bin/env python3
"""dmarc_check.py — summarize DMARC aggregate reports and flag problems.

Usage:  python3 scripts/dmarc_check.py report.zip [report2.xml.gz ...]
Exit:   0 nothing flagged, 1 something flagged, 2 a file could not be read.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dmarc_report import DmarcReportError, format_summary, parse_report  # noqa: E402


def main(paths):
    if not paths:
        print(__doc__.strip())
        return 2
    status = 0
    for path in paths:
        print(f'== {os.path.basename(path)}')
        try:
            with open(path, 'rb') as fh:
                summary = parse_report(fh.read(), filename=path)
        except (OSError, DmarcReportError) as e:
            print(f'  could not read: {e}')
            status = 2
            continue
        print(format_summary(summary))
        if summary['flags'] and status == 0:
            status = 1
    return status


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
