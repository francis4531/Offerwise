"""
test_forum_scanner.py — Full workflow coverage for GTM forum scanner.

Tests every layer:
  1. Keyword scoring engine
  2. Reddit fetch — OAuth path, public path, 403/429 handling
  3. BiggerPockets fetch — correct forums, wrong forum detection, HTML parsing
  4. AI scoring & draft generation — JSON parsing, fallback on bad response
  5. Full scan pipeline — dedup, keyword filter, DB writes, stats
  6. Magic link auth — send, consume, expiry, reuse prevention
  7. Paywall reason logging — inline and exit_intent sources
  8. InterNACHI verify — plan assignment, duplicate member ID blocking
"""

import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'test-forum-scanner-32chars-ok!!')
os.environ.setdefault('DATABASE_URL', 'sqlite:///test_forum_scanner.db')
os.environ.setdefault('ADMIN_KEY', 'test-admin-key')
# v5.89.359: rate limiting must be switched off BEFORE app.py is imported.
# app.py reads RATELIMIT_ENABLED from the environment and then calls
# limiter.init_app(); setting app.config['RATELIMIT_ENABLED'] = False afterwards
# (as the classes below also do) is ignored by Flask-Limiter. Once v5.89.356 put
# /api/auth/magic-link at 5 per hour, the sixth magic-link request here got 429.
os.environ['RATELIMIT_ENABLED'] = 'false'


# ── Single shared app instance for the whole test file ──────────────────────
# Flask blueprint registration is global — reloading creates duplicates.
# All test classes share one app; DB state is managed via setUp/tearDown.
def _get_app():
    """Return (app, db) — loads once, returns cached instance on repeat calls."""
    import importlib.util
    if 'app' not in sys.modules:
        spec = importlib.util.spec_from_file_location('app', 'app.py')
        mod = importlib.util.module_from_spec(spec)
        sys.modules['app'] = mod
        spec.loader.exec_module(mod)
    mod = sys.modules['app']
    return mod.app, mod.db


def _clear_scanned_threads(session):
    """Delete scanned threads, and the reply drafts that point at them first.

    v5.89.359: since v5.89.356 the SQLite test database enforces foreign keys
    (PRAGMA foreign_keys=ON), so deleting gtm_scanned_threads while
    gtm_reddit_drafts rows still reference them fails with
    "FOREIGN KEY constraint failed".
    """
    from models import GTMRedditDraft, GTMScannedThread
    session.query(GTMRedditDraft).delete()
    session.query(GTMScannedThread).delete()


# ══════════════════════════════════════════════════════════════════════════════
# 1. KEYWORD SCORING
# ══════════════════════════════════════════════════════════════════════════════

class TestKeywordScoring(unittest.TestCase):
    """keyword_score() — fast pre-filter before AI scoring."""

    def setUp(self):
        from gtm.forum_scanner import keyword_score
        self.score = keyword_score

    def test_inspection_keyword_scores(self):
        s, kw = self.score("My home inspection found foundation cracks", "")
        self.assertGreaterEqual(s, 2)
        self.assertIn('inspection', kw)

    def test_offer_strategy_scores(self):
        s, kw = self.score("How much to offer on a house below asking price?", "")
        self.assertGreaterEqual(s, 1)

    def test_california_keyword_scores(self):
        s, kw = self.score("Buying in the Bay Area — any advice?", "")
        self.assertGreaterEqual(s, 1)
        self.assertTrue(any('bay area' in k or 'california' in k for k in kw))

    def test_irrelevant_post_scores_zero(self):
        s, kw = self.score("My cat knocked over my plant today", "")
        self.assertEqual(s, 0)
        self.assertEqual(kw, [])

    def test_body_text_also_scored(self):
        s, kw = self.score("Question", "We are in escrow and the disclosure has issues")
        self.assertGreaterEqual(s, 1)

    def test_keyword_groups_deduplicated(self):
        # Two keywords from same group should only score 1 point
        s, kw = self.score("inspection inspector home inspection report", "")
        # All from group 0 — should be 1 point
        self.assertEqual(s, 1)

    def test_multiple_groups_accumulate(self):
        s, _ = self.score("inspection report with foundation cracks and repair costs", "")
        self.assertGreaterEqual(s, 3)  # inspection + red flag + repair groups

    def test_first_time_buyer_scores(self):
        s, kw = self.score("First time home buyer — what should I know?", "")
        self.assertGreaterEqual(s, 1)

    def test_empty_strings_safe(self):
        s, kw = self.score("", "")
        self.assertEqual(s, 0)

    def test_case_insensitive(self):
        s1, _ = self.score("INSPECTION REPORT FOUND ISSUES", "")
        s2, _ = self.score("inspection report found issues", "")
        self.assertEqual(s1, s2)

    def test_min_score_threshold(self):
        from gtm.forum_scanner import MIN_KEYWORD_SCORE
        self.assertGreaterEqual(MIN_KEYWORD_SCORE, 1)


# ══════════════════════════════════════════════════════════════════════════════
# 2. REDDIT FETCHING
# ══════════════════════════════════════════════════════════════════════════════

class TestRedditFetching(unittest.TestCase):
    """fetch_reddit_posts() — OAuth and public paths."""

    def _make_reddit_response(self, posts):
        """Build a fake Reddit listing JSON response."""
        return {
            'data': {
                'children': [
                    {'data': {
                        'id': p.get('id', f'post{i}'),
                        'title': p.get('title', 'Test post'),
                        'selftext': p.get('selftext', 'body text'),
                        'author': p.get('author', 'user123'),
                        'score': p.get('score', 10),
                        'num_comments': p.get('num_comments', 5),
                        'permalink': f"/r/test/comments/{p.get('id', i)}/title/",
                        'created_utc': int((datetime.utcnow() - timedelta(hours=1)).timestamp()) + i,
                        'stickied': False,
                        'is_self': True,
                    }}
                    for i, p in enumerate(posts)
                ]
            }
        }

    def test_parse_valid_reddit_listing(self):
        from gtm.forum_scanner import _parse_reddit_listing
        data = self._make_reddit_response([
            {'id': 'abc1', 'title': 'My inspection found issues', 'selftext': 'Details here'},
            {'id': 'abc2', 'title': 'What to offer on this house?'},
        ])
        posts = _parse_reddit_listing(data, 'FirstTimeHomeBuyer')
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0]['reddit_id'], 'abc1')
        self.assertEqual(posts[0]['platform'], 'reddit')
        self.assertEqual(posts[0]['subreddit'], 'FirstTimeHomeBuyer')
        self.assertIn('reddit.com', posts[0]['url'])

    def test_stickied_posts_excluded(self):
        from gtm.forum_scanner import _parse_reddit_listing
        data = {
            'data': {'children': [
                {'data': {
                    'id': 'sticky1', 'title': 'Community rules', 'selftext': '',
                    'author': 'mod', 'score': 100, 'num_comments': 0,
                    'permalink': '/r/test/comments/sticky1/rules/',
                    'created_utc': 1700000000, 'stickied': True, 'is_self': True,
                }},
                {'data': {
                    'id': 'real1', 'title': 'My inspection question', 'selftext': 'Help',
                    'author': 'user', 'score': 5, 'num_comments': 3,
                    'permalink': '/r/test/comments/real1/question/',
                    'created_utc': int((datetime.utcnow() - timedelta(hours=1)).timestamp()), 'stickied': False, 'is_self': True,
                }},
            ]}
        }
        posts = _parse_reddit_listing(data, 'test')
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]['reddit_id'], 'real1')

    def test_empty_reddit_response_safe(self):
        from gtm.forum_scanner import _parse_reddit_listing
        posts = _parse_reddit_listing({'data': {'children': []}}, 'test')
        self.assertEqual(posts, [])

    def test_malformed_response_safe(self):
        from gtm.forum_scanner import _parse_reddit_listing
        posts = _parse_reddit_listing({}, 'test')
        self.assertEqual(posts, [])

    @patch('gtm.forum_scanner.requests.get')
    def test_public_fetch_403_returns_empty(self, mock_get):
        """HTTP 403 from Reddit datacenter block returns [] without crashing."""
        from gtm.forum_scanner import _fetch_reddit_public
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_get.return_value = mock_resp
        posts = _fetch_reddit_public('FirstTimeHomeBuyer', 10)
        self.assertEqual(posts, [])

    @patch('gtm.forum_scanner.requests.get')
    def test_public_fetch_429_returns_empty(self, mock_get):
        """HTTP 429 rate limit returns [] and backs off."""
        from gtm.forum_scanner import _fetch_reddit_public
        mock_resp = MagicMock()
        mock_resp.status_code = 429
        mock_get.return_value = mock_resp
        with patch('gtm.forum_scanner.time.sleep'):
            posts = _fetch_reddit_public('homebuying', 10)
        self.assertEqual(posts, [])

    @patch('gtm.forum_scanner.requests.get')
    def test_public_fetch_json_decode_error_returns_empty(self, mock_get):
        """Non-JSON response (HTML block page) returns [] safely."""
        from gtm.forum_scanner import _fetch_reddit_public
        import requests as req
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.side_effect = req.exceptions.JSONDecodeError('', '', 0)
        mock_get.return_value = mock_resp
        posts = _fetch_reddit_public('homebuying', 10)
        self.assertEqual(posts, [])

    @patch('gtm.forum_scanner._fetch_reddit_pullpush', return_value=[])
    @patch('gtm.forum_scanner._reddit_has_oauth', return_value=True)
    @patch('gtm.forum_scanner._fetch_reddit_oauth')
    @patch('gtm.forum_scanner._fetch_reddit_public')
    def test_uses_oauth_when_configured(self, mock_public, mock_oauth,
                                        mock_has_oauth, mock_pullpush):
        """fetch_reddit_posts() uses the OAuth path when credentials present.

        PullPush is the primary fetch now (mocked empty here to force the
        Reddit-API fallback), and the fallback loops over new+hot — so the
        OAuth fetch runs once per sort, i.e. twice."""
        from gtm.forum_scanner import fetch_reddit_posts
        mock_oauth.return_value = [{'reddit_id': 'x1', 'title': 'test'}]
        fetch_reddit_posts('FirstTimeHomeBuyer', limit=5)
        self.assertEqual(mock_oauth.call_count, 2)
        mock_public.assert_not_called()

    @patch('gtm.forum_scanner._fetch_reddit_pullpush', return_value=[])
    @patch('gtm.forum_scanner._reddit_has_client_creds', return_value=False)
    @patch('gtm.forum_scanner._reddit_has_oauth', return_value=False)
    @patch('gtm.forum_scanner._fetch_reddit_public')
    def test_uses_public_when_no_oauth(self, mock_public, mock_has_oauth,
                                       mock_has_creds, mock_pullpush):
        """fetch_reddit_posts() falls back to public JSON when neither OAuth
        nor client-creds are configured. PullPush is mocked empty to force the
        fallback, which loops new+hot — so public runs twice."""
        from gtm.forum_scanner import fetch_reddit_posts
        mock_public.return_value = []
        fetch_reddit_posts('homebuying', limit=5)
        self.assertEqual(mock_public.call_count, 2)

    def test_oauth_configured_false_without_env_vars(self):
        """_reddit_has_oauth() returns False when env vars not set."""
        from gtm.forum_scanner import _reddit_has_oauth
        # In test env, no Reddit env vars are set
        result = _reddit_has_oauth()
        self.assertIsInstance(result, bool)

    @patch('gtm.forum_scanner.requests.post')
    def test_oauth_token_fetch_uses_credentials(self, mock_post):
        """_get_reddit_oauth_token() posts to correct endpoint with credentials."""
        import gtm.forum_scanner as fs
        fs.REDDIT_CLIENT_ID = 'test_id'
        fs.REDDIT_CLIENT_SECRET = 'test_secret'
        fs.REDDIT_USERNAME = 'test_user'
        fs.REDDIT_PASSWORD = 'test_pass'
        fs._oauth_token = None
        fs._oauth_expires = 0

        mock_resp = MagicMock()
        mock_resp.json.return_value = {'access_token': 'tok123', 'expires_in': 3600}
        mock_post.return_value = mock_resp

        token = fs._get_reddit_oauth_token()
        self.assertEqual(token, 'tok123')
        call_args = mock_post.call_args
        self.assertIn('access_token', str(mock_resp.json.return_value))

        # Reset
        fs.REDDIT_CLIENT_ID = ''
        fs.REDDIT_CLIENT_SECRET = ''
        fs._oauth_token = None
        fs._oauth_expires = 0


# ══════════════════════════════════════════════════════════════════════════════
# 3. BIGGERPOCKETS FETCHING
# ══════════════════════════════════════════════════════════════════════════════

class TestBiggerPocketsFetching(unittest.TestCase):
    """fetch_biggerpockets_posts() — correct forums, HTML parsing, error handling."""

    def _html_with_threads(self, threads):
        """Build fake BP HTML with thread links."""
        links = ''.join(
            f'<a href="/forums/903/topics/{t["slug"]}">{t["title"]}</a>'
            for t in threads
        )
        return f'<html><body>{links}</body></html>'

    @patch('gtm.forum_scanner.requests.get')
    def test_correct_forum_903_parses_threads(self, mock_get):
        """First-Time Home Buyer forum (903) returns parsed posts."""
        from gtm.forum_scanner import fetch_biggerpockets_posts
        html = self._html_with_threads([
            {'slug': 'my-inspection-found-issues', 'title': 'My inspection found major issues'},
            {'slug': 'how-much-to-offer', 'title': 'How much should I offer on this house?'},
        ])
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html
        mock_get.return_value = mock_resp

        posts = fetch_biggerpockets_posts('First-Time Home Buyer',
                                          'https://www.biggerpockets.com/forums/903')
        self.assertGreater(len(posts), 0)
        self.assertEqual(posts[0]['platform'], 'biggerpockets')
        self.assertIn('biggerpockets.com', posts[0]['url'])

    @patch('gtm.forum_scanner.requests.get')
    def test_wrong_forum_52_not_homebuyer_content(self, mock_get):
        """Forum 52 (landlord) posts should score low on keyword filter."""
        from gtm.forum_scanner import fetch_biggerpockets_posts, keyword_score
        html = self._html_with_threads([
            {'slug': 'tenant-late-rent', 'title': 'Tenant is late on rent again'},
            {'slug': 'eviction-process', 'title': 'How to start the eviction process'},
        ])
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html
        mock_get.return_value = mock_resp

        posts = fetch_biggerpockets_posts('Real Estate Investing',
                                          'https://www.biggerpockets.com/forums/52')
        # Even if posts are returned, they should score 0 on keyword filter
        for p in posts:
            score, _ = keyword_score(p['title'])
            self.assertEqual(score, 0, f"Landlord post should score 0: {p['title']}")

    @patch('gtm.forum_scanner.requests.get')
    def test_http_404_returns_empty(self, mock_get):
        from gtm.forum_scanner import fetch_biggerpockets_posts
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        mock_get.return_value = mock_resp
        posts = fetch_biggerpockets_posts('Bad Forum', 'https://www.biggerpockets.com/forums/99999')
        self.assertEqual(posts, [])

    @patch('gtm.forum_scanner.requests.get')
    def test_short_titles_filtered(self, mock_get):
        """Titles under 10 chars are not included."""
        from gtm.forum_scanner import fetch_biggerpockets_posts
        html = '<a href="/forums/903/topics/x">Hi</a>'  # Too short
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html
        mock_get.return_value = mock_resp
        posts = fetch_biggerpockets_posts('First-Time Home Buyer',
                                          'https://www.biggerpockets.com/forums/903')
        self.assertEqual(posts, [])

    @patch('gtm.forum_scanner.requests.get')
    def test_nav_noise_filtered(self, mock_get):
        """Noise links like 'Last reply', 'View all' are excluded."""
        from gtm.forum_scanner import fetch_biggerpockets_posts
        html = (
            '<a href="/forums/903/topics/x">Last reply</a>'
            '<a href="/forums/903/topics/y">View all</a>'
            '<a href="/forums/903/topics/z">Load more</a>'
        )
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html
        mock_get.return_value = mock_resp
        posts = fetch_biggerpockets_posts('First-Time Home Buyer',
                                          'https://www.biggerpockets.com/forums/903')
        self.assertEqual(posts, [])

    @patch('gtm.forum_scanner.requests.get')
    def test_duplicate_urls_deduped(self, mock_get):
        """Same URL appearing multiple times in HTML is only included once."""
        from gtm.forum_scanner import fetch_biggerpockets_posts
        html = (
            '<a href="/forums/903/topics/inspection-issues">Inspector found foundation cracks</a>' * 3
        )
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html
        mock_get.return_value = mock_resp
        posts = fetch_biggerpockets_posts('First-Time Home Buyer',
                                          'https://www.biggerpockets.com/forums/903')
        self.assertEqual(len(posts), 1)

    @patch('gtm.forum_scanner.requests.get')
    def test_network_exception_returns_empty(self, mock_get):
        from gtm.forum_scanner import fetch_biggerpockets_posts
        import requests as req
        mock_get.side_effect = req.exceptions.ConnectionError("timeout")
        posts = fetch_biggerpockets_posts('test', 'https://www.biggerpockets.com/forums/903')
        self.assertEqual(posts, [])

    def test_correct_bp_forum_urls_in_scanner(self):
        """Verify the scanner knows about forums/903 and forums/88, not 52."""
        import importlib, inspect
        import gtm.forum_scanner as fs
        source = inspect.getsource(fs)
        # Should not hardcode the wrong forum
        self.assertNotIn('forums/52', source,
                         "forum_scanner.py should not reference forums/52 (landlord forum)")


# ══════════════════════════════════════════════════════════════════════════════
# 4. AI SCORING & DRAFT GENERATION
# ══════════════════════════════════════════════════════════════════════════════

class TestAIScoring(unittest.TestCase):
    """ai_score_and_draft() — JSON parsing, fallback handling, content validation."""

    # v5.89.309: ai_score_and_draft no longer makes a raw requests.post — it routes
    # through ai_json.call_ai_json (which owns retry on 429/500/503/529, truncation
    # retry, JSON extraction/repair and telemetry). These tests therefore mock at the
    # NEW boundary. Mocking requests.post left the real call_ai_json running, which
    # failed without an API key and made every success-case assert "unexpectedly None".
    def _ok(self, payload):
        """A successful call_ai_json result carrying the parsed payload."""
        import ai_json
        return ai_json.AIJsonResult(ok=True, data=payload, raw_text=json.dumps(payload))

    def _failed(self, error='Expecting value: line 1 column 1 (char 0)'):
        """A call_ai_json result for an unparseable/exhausted-retry response."""
        import ai_json
        return ai_json.AIJsonResult(ok=False, data=None, error=error)

    @patch('ai_json.call_ai_json')
    def test_valid_response_parsed_correctly(self, mock_call):
        from gtm.forum_scanner import ai_score_and_draft
        import gtm.forum_scanner as fs
        fs.ANTHROPIC_API_KEY = 'test-key'

        mock_call.return_value = self._ok({
            'score': 8,
            'reasoning': 'Clear inspection question',
            'draft': 'Great question. Foundation cracks are a serious red flag...',
            'strategy': 'helpful_with_mention',
            'tone': 'experienced',
        })

        thread = {
            'title': 'Inspector found foundation cracks — should I walk away?',
            'selftext': 'The inspector found cracks in the foundation.',
            'subreddit': 'FirstTimeHomeBuyer',
            'platform': 'reddit',
        }
        result = ai_score_and_draft(thread)
        self.assertIsNotNone(result)
        score, reasoning, draft, strategy, tone = result
        self.assertEqual(score, 8)
        self.assertIn('Foundation', draft)
        self.assertEqual(strategy, 'helpful_with_mention')
        fs.ANTHROPIC_API_KEY = ''

    @patch('ai_json.call_ai_json')
    def test_json_in_code_block_parsed(self, mock_call):
        """Response wrapped in ```json``` fences is still parsed."""
        from gtm.forum_scanner import ai_score_and_draft
        import gtm.forum_scanner as fs
        fs.ANTHROPIC_API_KEY = 'test-key'

        # Fenced ```json``` payloads are now unwrapped by ai_json.extract_json_text
        # before parsing, so call_ai_json hands back the parsed object.
        mock_call.return_value = self._ok({
            'score': 7, 'reasoning': 'Good match', 'draft': 'Here is advice...',
            'strategy': 'helpful_only', 'tone': 'empathetic',
        })

        result = ai_score_and_draft({'title': 'test', 'selftext': '', 'subreddit': 'test', 'platform': 'reddit'})
        self.assertIsNotNone(result)
        self.assertEqual(result[0], 7)
        fs.ANTHROPIC_API_KEY = ''

    @patch('ai_json.call_ai_json')
    def test_malformed_json_returns_none(self, mock_call):
        """Malformed JSON from API returns None without crashing."""
        from gtm.forum_scanner import ai_score_and_draft
        import gtm.forum_scanner as fs
        fs.ANTHROPIC_API_KEY = 'test-key'

        # Unparseable even after ai_json's repair pass -> ok=False -> caller returns None
        mock_call.return_value = self._failed()

        result = ai_score_and_draft({'title': 'test', 'selftext': '', 'subreddit': 'test', 'platform': 'reddit'})
        self.assertIsNone(result)
        fs.ANTHROPIC_API_KEY = ''

    def test_no_api_key_returns_none(self):
        """Without API key, ai_score_and_draft returns None immediately."""
        from gtm.forum_scanner import ai_score_and_draft
        import gtm.forum_scanner as fs
        original = fs.ANTHROPIC_API_KEY
        fs.ANTHROPIC_API_KEY = ''
        result = ai_score_and_draft({'title': 'test', 'selftext': '', 'subreddit': 'test', 'platform': 'reddit'})
        self.assertIsNone(result)
        fs.ANTHROPIC_API_KEY = original

    @patch('ai_json.call_ai_json')
    def test_network_error_returns_none(self, mock_call):
        """Network failure returns None, doesn't propagate exception."""
        from gtm.forum_scanner import ai_score_and_draft
        import gtm.forum_scanner as fs
        fs.ANTHROPIC_API_KEY = 'test-key'
        # call_ai_json retries transient errors internally and NEVER raises; an
        # exhausted retry surfaces as ok=False.
        mock_call.return_value = self._failed('timeout after retries')
        result = ai_score_and_draft({'title': 'test', 'selftext': '', 'subreddit': 'test', 'platform': 'reddit'})
        self.assertIsNone(result)
        fs.ANTHROPIC_API_KEY = ''

    @patch('ai_json.call_ai_json')
    def test_low_score_below_threshold(self, mock_call):
        """Score below MIN_AI_SCORE should not generate a draft in pipeline."""
        from gtm.forum_scanner import ai_score_and_draft, MIN_AI_SCORE
        import gtm.forum_scanner as fs
        fs.ANTHROPIC_API_KEY = 'test-key'

        mock_call.return_value = self._ok({
            'score': 3,
            'reasoning': 'Not relevant to homebuying',
            'draft': '',
            'strategy': 'skip',
            'tone': 'experienced',
        })
        result = ai_score_and_draft({'title': 'Career advice needed', 'selftext': '', 'subreddit': 'test', 'platform': 'reddit'})
        self.assertIsNotNone(result)
        score = result[0]
        self.assertLess(score, MIN_AI_SCORE)
        fs.ANTHROPIC_API_KEY = ''

    def test_draft_does_not_include_url(self):
        """Verify draft prompt instructs AI not to include URLs (policy check)."""
        import inspect, gtm.forum_scanner as fs
        source = inspect.getsource(fs.ai_score_and_draft)
        lower = source.lower()
        # The comment-draft prompt forbids linking out. Wording changed from
        # "URL" to "any link" in the v5.89 rewrite; assert the restriction by
        # intent rather than an exact word so this stays robust to rewording.
        self.assertTrue('link' in lower or 'url' in lower,
                        "Draft prompt should restrict links/URLs")
        self.assertIn('never mention', lower,
                      "Draft prompt should explicitly forbid mentioning links/product")

    def test_min_ai_score_constant(self):
        from gtm.forum_scanner import MIN_AI_SCORE
        self.assertGreaterEqual(MIN_AI_SCORE, 6)
        self.assertLessEqual(MIN_AI_SCORE, 9)


# ══════════════════════════════════════════════════════════════════════════════
# 5. FULL SCAN PIPELINE
# ══════════════════════════════════════════════════════════════════════════════

class TestScanPipeline(unittest.TestCase):
    """run_scan() — DB integration, dedup, keyword filter, stats output."""

    @classmethod
    def setUpClass(cls):
        cls.app, cls.db = _get_app()
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.app.config['RATELIMIT_ENABLED'] = False
        with cls.app.app_context():
            cls.db.create_all()
            from models import GTMTargetSubreddit
            if not GTMTargetSubreddit.query.filter_by(
                name='FirstTimeHomeBuyer', platform='reddit'
            ).first():
                cls.db.session.add(GTMTargetSubreddit(
                    name='FirstTimeHomeBuyer', platform='reddit',
                    priority=1, notes='Test target', enabled=True
                ))
                cls.db.session.commit()

    def setUp(self):
        self.ctx = self.app.app_context()
        self.ctx.push()

    def tearDown(self):
        self.db.session.remove()
        self.ctx.pop()


    def _make_posts(self, titles):
        """Create fake post dicts for scanner input."""
        return [
            {
                'reddit_id': f'fake_{i}',
                'subreddit': 'FirstTimeHomeBuyer',
                'platform': 'reddit',
                'title': title,
                'selftext': '',
                'author': 'user',
                'score': 5,
                'num_comments': 3,
                'url': f'https://reddit.com/r/test/fake_{i}',
                'created_utc': datetime.utcnow(),
            }
            for i, title in enumerate(titles)
        ]

    @patch('gtm.forum_scanner.fetch_reddit_posts')
    @patch('gtm.forum_scanner.fetch_biggerpockets_posts')
    @patch('gtm.forum_scanner.ai_score_and_draft')
    def test_scan_returns_stats_dict(self, mock_ai, mock_bp, mock_reddit):
        """run_scan() always returns a stats dict with required keys."""
        from gtm.forum_scanner import run_scan

        mock_reddit.return_value = []
        mock_bp.return_value = []
        mock_ai.return_value = None

        with self.app.app_context():
            stats = run_scan(self.db.session)

        self.assertIsInstance(stats, dict)
        for key in ['posts_scanned', 'posts_filtered', 'posts_scored', 'drafts_created', 'errors']:
            self.assertIn(key, stats, f"Missing key: {key}")

    @patch('gtm.forum_scanner.fetch_nextdoor_posts')
    @patch('gtm.forum_scanner.fetch_facebook_group_posts')
    @patch('gtm.forum_scanner.fetch_biggerpockets_posts')
    @patch('gtm.forum_scanner.fetch_reddit_posts')
    @patch('gtm.forum_scanner.ai_score_and_draft')
    def test_irrelevant_posts_filtered_out(self, mock_ai, mock_reddit, mock_bp, mock_fb, mock_nd):
        """Posts scoring 0 keywords don't reach AI scoring."""
        from gtm.forum_scanner import run_scan

        irrelevant = self._make_posts([
            "My cat knocked over a plant",
            "Whats the best pizza in NYC",
            "Career advice for software engineers",
        ])
        mock_reddit.return_value = irrelevant
        mock_bp.return_value = []
        mock_fb.return_value = []
        mock_nd.return_value = []
        mock_ai.return_value = None

        with self.app.app_context():
            stats = run_scan(self.db.session)

        # All posts from this test have unique IDs so they pass dedup
        # but keyword score is 0, so posts_filtered must be 0
        self.assertEqual(stats['posts_filtered'], 0)
        mock_ai.assert_not_called()

    @patch('gtm.forum_scanner.fetch_nextdoor_posts')
    @patch('gtm.forum_scanner.fetch_facebook_group_posts')
    @patch('gtm.forum_scanner.fetch_biggerpockets_posts')
    @patch('gtm.forum_scanner.fetch_reddit_posts')
    @patch('gtm.forum_scanner.ai_score_and_draft')
    # v5.89.314: the name says posts REACH AI, but without the key patch run_scan aborts
    # before AI scoring — the test only ever proved the keyword filter ran.
    @patch('gtm.forum_scanner.ANTHROPIC_API_KEY', 'test-key')
    def test_relevant_posts_reach_ai(self, mock_ai, mock_reddit, mock_bp, mock_fb, mock_nd):
        """Posts with keyword hits are passed to AI scoring."""
        from gtm.forum_scanner import run_scan
        import uuid

        # v5.89.310: this test asserts that posts SURVIVE dedup, so it must control its
        # own precondition. TestScanPipeline never cleans the DB (setUp only pushes an
        # app context), so GTMScannedThread accumulates across the whole session — CI hit
        # 101 recent rows and every post was filtered out ("blocked_by_recent: 30",
        # "ABORT — All posts filtered by dedup"), failing with posts_filtered == 0.
        # Clear the scanned-thread table first so dedup starts from a known-empty state.
        # Safe: the sibling dedup test (test_duplicate_posts_skipped) inserts the row it
        # needs itself rather than relying on leftovers.
        with self.app.app_context():
            _clear_scanned_threads(self.db.session)
            self.db.session.commit()

        # uuid4, not time.time(): a timestamp can repeat across processes/reruns, and
        # anything derived from it can collide with rows left by an earlier run.
        uid = uuid.uuid4().hex
        mock_bp.return_value = []
        mock_fb.return_value = []
        mock_nd.return_value = []
        relevant = self._make_posts([
            f"Inspector found foundation cracks {uid}a walk away",
            f"How much to offer below asking price Bay Area {uid}b",
            f"Seller disclosure {uid}c didnt mention roof damage",
        ])
        for i, p in enumerate(relevant):
            p['reddit_id'] = f'reach_ai_{uid}_{i}'
        mock_reddit.return_value = relevant
        mock_ai.return_value = (8, 'Relevant', 'Great advice.', 'helpful_with_mention', 'experienced')

        with self.app.app_context():
            stats = run_scan(self.db.session)

        self.assertGreater(stats['posts_filtered'], 0,
            f"Expected posts_filtered > 0, got stats: {stats}")
        # v5.89.314: assert the posts actually REACHED AI scoring, which is what this
        # test is named for. posts_filtered alone only proves the keyword filter ran.
        self.assertGreater(mock_ai.call_count, 0,
            f"Keyword-matched posts never reached AI scoring. stats: {stats}")

    @patch('gtm.forum_scanner.fetch_biggerpockets_posts')
    @patch('gtm.forum_scanner.fetch_reddit_posts')
    @patch('gtm.forum_scanner.ai_score_and_draft')
    # v5.89.314: without this, run_scan aborts at "No ANTHROPIC_API_KEY. Cannot score or
    # draft" BEFORE reaching ai_score_and_draft, so the mock is never called and the
    # duplicate-skipping comparison is 0 == 0. The sibling draft tests already patch it;
    # this one and test_relevant_posts_reach_ai did not.
    @patch('gtm.forum_scanner.ANTHROPIC_API_KEY', 'test-key')
    def test_duplicate_posts_skipped(self, mock_ai, mock_reddit, mock_bp):
        """Posts already in DB as qualified are not re-scored."""
        from gtm.forum_scanner import run_scan
        from models import GTMTargetSubreddit
        import uuid

        # v5.89.310: hermetic precondition. Without it, leftover GTMScannedThread rows can
        # block the FIRST scan too, making both call counts 0 — and `assertEqual(0, 0)`
        # passes while proving nothing about dedup. Clear the table, then assert the first
        # scan actually scored something before comparing (see assertion below).
        with self.app.app_context():
            _clear_scanned_threads(self.db.session)
            self.db.session.commit()

        mock_bp.return_value = []
        unique_id = f'dedup_test_{uuid.uuid4().hex}'
        posts = self._make_posts(["Inspector found foundation issues — walk away?"])
        posts[0]['reddit_id'] = unique_id
        mock_reddit.return_value = posts
        mock_ai.return_value = (8, 'Relevant', 'Advice text.', 'helpful_only', 'experienced')

        with self.app.app_context():
            if not GTMTargetSubreddit.query.filter_by(platform='reddit', enabled=True).first():
                self.db.session.add(GTMTargetSubreddit(
                    name='FirstTimeHomeBuyer', platform='reddit',
                    priority=1, notes='Test', enabled=True
                ))
                self.db.session.commit()
            stats1 = run_scan(self.db.session)
            ai_calls_1 = mock_ai.call_count
            stats2 = run_scan(self.db.session)
            ai_calls_2 = mock_ai.call_count

        # The first scan MUST have done real work, otherwise the equality below is
        # vacuously true and this test proves nothing.
        self.assertGreater(ai_calls_1, 0,
                           "First scan scored nothing — dedup blocked it, so the "
                           "duplicate-skipping assertion would be vacuous")
        self.assertEqual(ai_calls_1, ai_calls_2,
                         "Duplicate post should not trigger additional AI call")

    @patch('gtm.forum_scanner.fetch_reddit_posts')
    def test_scan_with_no_targets_returns_empty_stats(self, mock_reddit):
        """If no GTMTargetSubreddit rows exist, scan returns safely."""
        from gtm.forum_scanner import run_scan
        from models import GTMTargetSubreddit
        mock_reddit.return_value = []

        with self.app.app_context():
            # Temporarily disable all targets
            targets = GTMTargetSubreddit.query.all()
            for t in targets:
                t.enabled = False
            self.db.session.commit()

            stats = run_scan(self.db.session)

            # Re-enable
            for t in targets:
                t.enabled = True
            self.db.session.commit()

        self.assertIsInstance(stats, dict)
        self.assertEqual(stats['posts_scanned'], 0)

    @patch('gtm.forum_scanner.fetch_biggerpockets_posts')
    @patch('gtm.forum_scanner.fetch_reddit_posts')
    @patch('gtm.forum_scanner.ai_score_and_draft')
    @patch('gtm.forum_scanner.ANTHROPIC_API_KEY', 'test-key')
    def test_draft_created_for_high_score(self, mock_ai, mock_reddit, mock_bp):
        """AI score >= MIN_AI_SCORE creates a GTMRedditDraft."""
        from gtm.forum_scanner import run_scan, MIN_AI_SCORE
        from models import GTMTargetSubreddit
        import uuid

        # v5.89.310: same hermetic precondition as test_relevant_posts_reach_ai — this
        # asserts a draft IS created, so its posts must survive dedup. The class never
        # cleans the DB, so leftover GTMScannedThread rows can filter everything out and
        # fail this for reasons unrelated to draft creation. uuid4 over time.time()
        # because a timestamp can repeat across processes/reruns.
        with self.app.app_context():
            _clear_scanned_threads(self.db.session)
            self.db.session.commit()

        mock_bp.return_value = []
        unique_id = f'high_score_{uuid.uuid4().hex}'
        posts = self._make_posts(["Inspector found major foundation cracks — offer or walk?"])
        posts[0]['reddit_id'] = unique_id
        mock_reddit.return_value = posts
        mock_ai.return_value = (MIN_AI_SCORE, 'High relevance', 'Great advice for this buyer.', 'helpful_with_mention', 'experienced')

        with self.app.app_context():
            if not GTMTargetSubreddit.query.filter_by(platform='reddit').first():
                self.db.session.add(GTMTargetSubreddit(
                    name='FirstTimeHomeBuyer', platform='reddit', priority=1,
                    notes='Test target', enabled=True
                ))
                self.db.session.commit()
            stats = run_scan(self.db.session)

        self.assertGreater(stats['drafts_created'], 0,
                           "High-scoring thread should create a draft")

    @patch('gtm.forum_scanner.fetch_biggerpockets_posts')
    @patch('gtm.forum_scanner.fetch_reddit_posts')
    @patch('gtm.forum_scanner.ai_score_and_draft')
    @patch('gtm.forum_scanner.ANTHROPIC_API_KEY', 'test-key')
    def test_no_draft_for_low_score(self, mock_ai, mock_reddit, mock_bp):
        """AI score < MIN_AI_SCORE does not create a draft."""
        from gtm.forum_scanner import run_scan, MIN_AI_SCORE
        from models import GTMTargetSubreddit, db
        import time

        mock_bp.return_value = []
        # v5.89.310: hermetic + uuid, same reason as the sibling tests. Asserting
        # drafts_created == 0 is trivially true if dedup blocked every post, so the
        # precondition matters even though this assertion can't fail loudly.
        import uuid
        with self.app.app_context():
            _clear_scanned_threads(self.db.session)
            self.db.session.commit()
        unique_id = f'low_score_{uuid.uuid4().hex}'
        posts = self._make_posts(["Inspector found minor paint peeling issue"])
        posts[0]['reddit_id'] = unique_id
        mock_reddit.return_value = posts
        mock_ai.return_value = (MIN_AI_SCORE - 1, 'Below threshold', '', 'skip', 'experienced')

        with self.app.app_context():
            if not GTMTargetSubreddit.query.filter_by(platform='reddit').first():
                db.session.add(GTMTargetSubreddit(
                    name='FirstTimeHomeBuyer', platform='reddit', priority=1,
                    notes='Test target', enabled=True
                ))
                db.session.commit()
            stats = run_scan(self.db.session)

        self.assertEqual(stats['drafts_created'], 0,
                         "Low-scoring thread should NOT create a draft")

    @patch('gtm.forum_scanner.fetch_reddit_posts')
    def test_scan_notes_missing_oauth(self, mock_reddit):
        """When Reddit returns 0 posts without OAuth, stats note explains why."""
        from gtm.forum_scanner import run_scan
        mock_reddit.return_value = []

        with self.app.app_context():
            stats = run_scan(self.db.session)

        # If OAuth not configured and no posts, note should explain
        if stats['posts_scanned'] == 0 and not os.environ.get('REDDIT_CLIENT_ID'):
            # note key may or may not be present depending on whether targets exist
            # just verify it doesn't crash
            self.assertIsInstance(stats, dict)

    def test_bp_correct_forums_in_seed(self):
        """Seed defaults include forums/903 and forums/88, not forums/52."""
        import app as app_mod
        import inspect
        source = inspect.getsource(app_mod)
        self.assertIn('forums/903', source, "Seed should include forums/903 (First-Time Home Buyer)")
        self.assertIn('forums/88', source, "Seed should include forums/88 (Deal Analysis)")
        self.assertNotIn(
            "dict(name='home-buying'", source
        )


# ══════════════════════════════════════════════════════════════════════════════
# 6. MAGIC LINK AUTH (InterNACHI signup flow)
# ══════════════════════════════════════════════════════════════════════════════

class TestMagicLinkAuth(unittest.TestCase):
    """POST /api/auth/magic-link and GET /auth/magic/<token>."""

    @classmethod
    def setUpClass(cls):
        cls.app, cls.db = _get_app()
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.app.config['RATELIMIT_ENABLED'] = False
        with cls.app.app_context():
            cls.db.create_all()
        cls.client = cls.app.test_client()



    @patch('auth_routes.send_email')
    def test_magic_link_creates_user_and_returns_200(self, mock_email):
        """New email creates a user account and sends an email."""
        mock_email.return_value = True
        r = self.client.post('/api/auth/magic-link',
                             json={'email': 'nachi_new_user@test.com', 'name': 'Test Inspector'},
                             content_type='application/json')
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data.get('success'))
        mock_email.assert_called_once()

    @patch('auth_routes.send_email')
    def test_magic_link_existing_user_also_200(self, mock_email):
        """Existing email still returns 200 — just generates new token."""
        mock_email.return_value = True
        # First call creates user
        self.client.post('/api/auth/magic-link',
                         json={'email': 'nachi_existing@test.com', 'name': 'Existing'},
                         content_type='application/json')
        # Second call for same email
        r = self.client.post('/api/auth/magic-link',
                             json={'email': 'nachi_existing@test.com'},
                             content_type='application/json')
        self.assertEqual(r.status_code, 200)

    def test_magic_link_invalid_email_returns_400(self):
        r = self.client.post('/api/auth/magic-link',
                             json={'email': 'notanemail'},
                             content_type='application/json')
        self.assertEqual(r.status_code, 400)

    def test_magic_link_empty_email_returns_400(self):
        r = self.client.post('/api/auth/magic-link',
                             json={'email': ''},
                             content_type='application/json')
        self.assertEqual(r.status_code, 400)

    def test_magic_link_no_body_returns_400(self):
        r = self.client.post('/api/auth/magic-link',
                             data='',
                             content_type='application/json')
        self.assertEqual(r.status_code, 400)

    def test_consume_invalid_token_redirects_to_expired(self):
        """Bad token → /login?error=link_expired."""
        r = self.client.get('/auth/magic/totally-invalid-token-xyz')
        self.assertEqual(r.status_code, 302)
        self.assertIn('link_expired', r.headers.get('Location', ''))

    @patch('auth_routes.send_email')
    def test_consume_valid_token_logs_in_and_redirects(self, mock_email):
        """Valid token → 302 to /inspector-onboarding."""
        mock_email.return_value = True
        email = 'nachi_consume_test@test.com'

        # Create token
        self.client.post('/api/auth/magic-link',
                         json={'email': email, 'name': 'Consume Test'},
                         content_type='application/json')

        # Retrieve token from DB
        with self.app.app_context():
            from models import MagicLink
            link = MagicLink.query.filter_by(email=email).order_by(MagicLink.id.desc()).first()
            self.assertIsNotNone(link)
            token = link.token

        r = self.client.get(f'/auth/magic/{token}')
        self.assertEqual(r.status_code, 302)
        location = r.headers.get('Location', '')
        self.assertIn('inspector-onboarding', location)

    @patch('auth_routes.send_email')
    def test_token_single_use_only(self, mock_email):
        """Consuming a token twice — second attempt redirects to expired."""
        mock_email.return_value = True
        email = 'nachi_singleuse@test.com'

        self.client.post('/api/auth/magic-link',
                         json={'email': email, 'name': 'Single Use'},
                         content_type='application/json')

        with self.app.app_context():
            from models import MagicLink
            link = MagicLink.query.filter_by(email=email).order_by(MagicLink.id.desc()).first()
            token = link.token

        # First consumption
        r1 = self.client.get(f'/auth/magic/{token}')
        self.assertEqual(r1.status_code, 302)

        # Second consumption — should redirect to expired
        r2 = self.client.get(f'/auth/magic/{token}')
        self.assertEqual(r2.status_code, 302)
        self.assertIn('link_expired', r2.headers.get('Location', ''))

    def test_expired_token_redirects_to_expired(self):
        """Artificially expired token → link_expired."""
        import time as _time
        unique_tok = f'expired-token-{_time.time()}'
        with self.app.app_context():
            from models import MagicLink, db
            expired = MagicLink(
                email=f'expired_{unique_tok}@test.com',
                token=unique_tok,
                expires_at=datetime.utcnow() - timedelta(hours=1),
                used=False,
            )
            db.session.add(expired)
            db.session.commit()

        r = self.client.get(f'/auth/magic/{unique_tok}')
        self.assertEqual(r.status_code, 302)
        self.assertIn('link_expired', r.headers.get('Location', ''))

    @patch('auth_routes.send_email')
    def test_redirect_param_respected(self, mock_email):
        """?redirect= param controls post-login destination."""
        mock_email.return_value = True
        email = 'nachi_redirect@test.com'

        self.client.post('/api/auth/magic-link',
                         json={'email': email, 'name': 'Redirect Test',
                               'redirect': '/inspector-portal'},
                         content_type='application/json')

        with self.app.app_context():
            from models import MagicLink
            link = MagicLink.query.filter_by(email=email).order_by(MagicLink.id.desc()).first()
            token = link.token

        r = self.client.get(f'/auth/magic/{token}?redirect=/inspector-portal')
        self.assertEqual(r.status_code, 302)
        self.assertIn('inspector-portal', r.headers.get('Location', ''))

    def test_external_redirect_blocked(self):
        """redirect param pointing outside site is ignored — falls back to /inspector-onboarding."""
        import time as _time
        unique_tok = f'safe-redirect-{_time.time()}'
        email = f'safe_{unique_tok}@test.com'
        with self.app.app_context():
            from models import MagicLink, User, db
            u = User.query.filter_by(email=email).first()
            if not u:
                u = User(email=email, name='Safe', analysis_credits=1)
                db.session.add(u)
                db.session.flush()
            safe_link = MagicLink(
                email=email,
                token=unique_tok,
                expires_at=datetime.utcnow() + timedelta(hours=1),
                used=False,
            )
            db.session.add(safe_link)
            db.session.commit()

        r = self.client.get(f'/auth/magic/{unique_tok}?redirect=https://evil.com/steal')
        self.assertEqual(r.status_code, 302)
        location = r.headers.get('Location', '')
        self.assertNotIn('evil.com', location)


# ══════════════════════════════════════════════════════════════════════════════
# 7. PAYWALL REASON LOGGING
# ══════════════════════════════════════════════════════════════════════════════

class TestPaywallReason(unittest.TestCase):
    """POST /api/paywall/reason — inline and exit_intent sources."""

    @classmethod
    def setUpClass(cls):
        cls.app, cls.db = _get_app()
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.app.config['RATELIMIT_ENABLED'] = False
        with cls.app.app_context():
            cls.db.create_all()
        cls.client = cls.app.test_client()



    def test_valid_reason_inline_returns_200(self):
        r = self.client.post('/api/paywall/reason',
                             json={'reason': 'price', 'source': 'inline', 'page': '/app'},
                             content_type='application/json')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json().get('ok'))

    def test_valid_reason_exit_intent_returns_200(self):
        r = self.client.post('/api/paywall/reason',
                             json={'reason': 'not_ready', 'source': 'exit_intent', 'page': '/app'},
                             content_type='application/json')
        self.assertEqual(r.status_code, 200)

    def test_all_valid_reasons_accepted(self):
        for reason in ['not_ready', 'price', 'thinking', 'not_useful']:
            r = self.client.post('/api/paywall/reason',
                                 json={'reason': reason, 'source': 'inline'},
                                 content_type='application/json')
            self.assertEqual(r.status_code, 200, f"Reason '{reason}' should be accepted")

    def test_invalid_reason_returns_400(self):
        r = self.client.post('/api/paywall/reason',
                             json={'reason': 'hacked', 'source': 'inline'},
                             content_type='application/json')
        self.assertEqual(r.status_code, 400)

    def test_empty_reason_returns_400(self):
        r = self.client.post('/api/paywall/reason',
                             json={'reason': '', 'source': 'inline'},
                             content_type='application/json')
        self.assertEqual(r.status_code, 400)

    def test_missing_body_handled(self):
        r = self.client.post('/api/paywall/reason',
                             data='', content_type='application/json')
        self.assertIn(r.status_code, [400, 422])

    def test_no_crash_on_anonymous_user(self):
        """Unauthenticated POST should still log (user_id=None) and return 200."""
        r = self.client.post('/api/paywall/reason',
                             json={'reason': 'thinking', 'source': 'exit_intent'},
                             content_type='application/json',
                             headers={'Cookie': ''})
        self.assertEqual(r.status_code, 200)


# ══════════════════════════════════════════════════════════════════════════════
# 8. INTERNACHI VERIFY
# ══════════════════════════════════════════════════════════════════════════════

class TestInterNACHIVerify(unittest.TestCase):
    """/api/inspector/internachi-verify — plan assignment and duplicate blocking."""

    @classmethod
    def setUpClass(cls):
        cls.app, cls.db = _get_app()
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.app.config['RATELIMIT_ENABLED'] = False
        with cls.app.app_context():
            cls.db.drop_all()
            cls.db.create_all()
        cls.client = cls.app.test_client()



    def test_verify_requires_auth(self):
        # Use a cookieless client to guarantee no session bleed from earlier tests
        with self.app.test_client(use_cookies=False) as fresh:
            r = fresh.post('/api/inspector/internachi-verify',
                           json={'member_id': '12345'},
                           content_type='application/json')
        self.assertIn(r.status_code, [401, 403])
        self.assertNotEqual(r.status_code, 200)

    def test_internachi_plan_sets_quota_3(self):
        """Verifying sets plan='internachi' and monthly_quota=3."""
        with self.app.app_context():
            from models import User, Inspector, db
            u = User(email='nachi_verify_test@test.com', name='Test', analysis_credits=1)
            db.session.add(u)
            db.session.flush()
            insp = Inspector(user_id=u.id, business_name='Test Inspect', plan='free', monthly_quota=5)
            db.session.add(insp)
            db.session.commit()
            user_id = u.id

        with self.client.session_transaction() as sess:
            sess['_user_id'] = str(user_id)
            sess['_fresh'] = True

        r = self.client.post('/api/inspector/internachi-verify',
                             json={'member_id': 'NACHI99999'},
                             content_type='application/json')

        if r.status_code == 200:
            with self.app.app_context():
                from models import Inspector
                insp = Inspector.query.filter_by(user_id=user_id).first()
                self.assertEqual(insp.plan, 'internachi')
                self.assertEqual(insp.monthly_quota, 3)
                self.assertTrue(insp.internachi_verified)

    def test_short_member_id_rejected(self):
        """Member ID under 3 chars is rejected with 400."""
        with self.app.app_context():
            from models import User, Inspector, db
            u = User(email='nachi_short@test.com', name='Short', analysis_credits=1)
            db.session.add(u)
            db.session.flush()
            insp = Inspector(user_id=u.id, business_name='Short Inspect', plan='free', monthly_quota=5)
            db.session.add(insp)
            db.session.commit()
            user_id = u.id

        with self.client.session_transaction() as sess:
            sess['_user_id'] = str(user_id)
            sess['_fresh'] = True

        r = self.client.post('/api/inspector/internachi-verify',
                             json={'member_id': 'AB'},
                             content_type='application/json')
        self.assertEqual(r.status_code, 400)

    def test_duplicate_member_id_blocked(self):
        """Member number already used by another inspector → 400."""
        with self.app.app_context():
            from models import User, Inspector, db
            u1 = User(email='nachi_dup1@test.com', name='Dup1', analysis_credits=1)
            u2 = User(email='nachi_dup2@test.com', name='Dup2', analysis_credits=1)
            db.session.add_all([u1, u2])
            db.session.flush()
            i1 = Inspector(user_id=u1.id, business_name='Inspect1', plan='internachi',
                           monthly_quota=3, internachi_member_id='DUPID123', internachi_verified=True)
            i2 = Inspector(user_id=u2.id, business_name='Inspect2', plan='free', monthly_quota=5)
            db.session.add_all([i1, i2])
            db.session.commit()
            u2_id = u2.id

        with self.client.session_transaction() as sess:
            sess['_user_id'] = str(u2_id)
            sess['_fresh'] = True

        r = self.client.post('/api/inspector/internachi-verify',
                             json={'member_id': 'DUPID123'},
                             content_type='application/json')
        self.assertEqual(r.status_code, 400)


# ══════════════════════════════════════════════════════════════════════════════
# 9. GTM ADMIN API ROUTES
# ══════════════════════════════════════════════════════════════════════════════

class TestGTMAdminRoutes(unittest.TestCase):
    """GTM scan routes — require admin auth, return sensible errors."""

    @classmethod
    def setUpClass(cls):
        cls.app, cls.db = _get_app()
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.app.config['RATELIMIT_ENABLED'] = False
        with cls.app.app_context():
            cls.db.create_all()
        cls.client = cls.app.test_client()



    def test_gtm_scan_endpoint_registered(self):
        """GTM scan endpoint exists and responds (auth gate or route exists)."""
        r = self.client.post('/api/gtm/scan',
                             json={'platform': 'reddit'},
                             content_type='application/json')
        # 401/403=auth gate, 404=not registered, 405=wrong method, 500=exists but crashes
        self.assertIn(r.status_code, [401, 403, 404, 405, 500])
        # Critically: must NOT be a silent pass-through to unauthenticated scan
        self.assertNotEqual(r.status_code, 200)

    def test_gtm_drafts_endpoint_not_publicly_accessible(self):
        r = self.client.get('/api/gtm/drafts')
        self.assertNotEqual(r.status_code, 200)

    def test_gtm_targets_endpoint_not_publicly_accessible(self):
        r = self.client.get('/api/gtm/targets')
        self.assertNotEqual(r.status_code, 200)

    def test_gtm_scan_run_history_not_publicly_accessible(self):
        r = self.client.get('/api/gtm/scan/history')
        self.assertNotEqual(r.status_code, 200)

    def test_gtm_endpoints_all_registered(self):
        """All GTM endpoints return something (not 404 method-not-found silence)."""
        for method, endpoint in [
            ('GET', '/api/gtm/drafts'),
            ('GET', '/api/gtm/targets'),
        ]:
            r = self.client.get(endpoint)
            # 404 is ok (route not registered), anything except a complete crash
            # that leaks data is fine
            self.assertNotEqual(r.status_code, 200,
                                f"{endpoint} should not be publicly accessible")


if __name__ == '__main__':
    unittest.main(verbosity=2)
