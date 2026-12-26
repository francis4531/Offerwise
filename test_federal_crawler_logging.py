"""test_federal_crawler_logging.py — v5.89.360

FederalDataCrawler's error paths call the module-level `logger`. It was never
defined, so the first bad row (or a failed batch commit) raised NameError and
ended the whole crawl instead of skipping the row.
"""
import ast
import logging
import os

import ml_ingestion.socrata_crawler as crawler

HERE = os.path.dirname(os.path.abspath(__file__))


def test_module_logger_exists():
    assert isinstance(crawler.logger, logging.Logger)


def test_every_logger_call_has_a_definition():
    """Any module that calls logger.<x>() must define `logger` at module level."""
    path = os.path.join(HERE, 'ml_ingestion', 'socrata_crawler.py')
    tree = ast.parse(open(path, encoding='utf-8').read())
    uses = any(isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
               and n.value.id == 'logger' for n in ast.walk(tree))
    defines = any(isinstance(n, ast.Assign) and any(
        isinstance(t, ast.Name) and t.id == 'logger' for t in n.targets) for n in tree.body)
    assert not uses or defines
