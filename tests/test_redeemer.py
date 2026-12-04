from datetime import datetime, timezone
import json
from unittest.mock import MagicMock

import pytest

import humblesteamkeysredeemer as hskr


def test_parse_rsc_library_page_valid():
    payload = {
        "results": [
            {
                "id": "ent-1",
                "itemType": "content-entitlement",
                "productEntitlementId": "prod-1",
                "title": "Portal 2",
                "subTitle": "October 2026 Humble Choice",
                "entitlements": {
                    "keys": [
                        {
                            "id": "key-1",
                            "title": "Portal 2",
                            "type": "steam",
                            "keyIntegrationId": "steam",
                            "redeemedAt": "2026-10-15T12:00:00Z",
                            "redemptionData": {"keyFormatted": "AAAAA-BBBBB-CCCCC"},
                            "expired": False,
                            "outOfStock": False,
                            "giftStatus": None,
                        }
                    ]
                },
            }
        ],
        "pagination": {"page": 1, "totalPages": 3, "totalDocs": 450},
        "success": True,
    }
    rsc = '0:["$@1",["build-id",null]]\n1:' + json.dumps(payload) + "\n"
    results, total_pages, total_docs = hskr.parse_rsc_library_page(rsc)
    assert results is not None
    assert len(results) == 1
    assert total_pages == 3
    assert total_docs == 450


def test_parse_rsc_library_page_invalid():
    assert hskr.parse_rsc_library_page("") == (None, 0, 0)
    assert hskr.parse_rsc_library_page("<html>error</html>") == (None, 0, 0)


def test_parse_rsc_redeem_response():
    rsc_ok = '0:{"a":1}\n1:{"success":true,"key":"11111-22222-33333"}\n'
    parsed = hskr.parse_rsc_redeem_response(rsc_ok)
    assert parsed["success"] is True
    assert parsed["key"] == "11111-22222-33333"

    rsc_err = '1:{"success":false,"errorKind":"out_of_stock"}\n'
    parsed_err = hskr.parse_rsc_redeem_response(rsc_err)
    assert parsed_err["success"] is False
    assert parsed_err["errorKind"] == "out_of_stock"


def test_extract_key_from_content_html():
    flight_row = '5:{"entitlements":{"keys":[{"id":"k-42","redemptionData":{"keyFormatted":"ABCDE-12345-FGHIJ"}}]}}\n'
    html = f"<html><script>self.__next_f.push([1,{json.dumps(flight_row)}])</script></html>"
    assert hskr.extract_key_from_content_html(html, key_id="k-42") == "ABCDE-12345-FGHIJ"
    assert hskr.extract_key_from_content_html(html, key_id="other") == "ABCDE-12345-FGHIJ"


def test_parse_library_results_classifies_keys():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    raw_results = [
        {"id": "skip-me", "itemType": "bundle"},
        {
            "id": "ent-1",
            "itemType": "content-entitlement",
            "productEntitlementId": "prod-1",
            "title": "Game One",
            "subTitle": "Indie Bundle",
            "entitlements": {
                "keys": [
                    {
                        "id": "k1",
                        "title": "Game One",
                        "type": "steam",
                        "redeemedAt": None,
                        "redemptionData": {},
                        "expired": False,
                        "unavailableAfter": "2027-01-01T00:00:00Z",
                    },
                    {
                        "id": "k1",  # duplicate should be skipped
                        "title": "Game One",
                        "type": "steam",
                    },
                    {
                        "id": "k2",
                        "title": "Expired Game",
                        "type": "steam",
                        "redeemedAt": None,
                        "unavailableAfter": "2025-01-01T00:00:00Z",
                    },
                    {
                        "id": "k3",
                        "title": "Gifted Game",
                        "type": "steam",
                        "giftStatus": "gifted",
                    },
                    {
                        "id": "k4",
                        "title": "Revealed Without Inline Key",
                        "type": "steam",
                        "redeemedAt": "2026-11-01T00:00:00Z",
                    },
                    {
                        "id": "k5",
                        "title": "Epic Game",
                        "type": "epic",
                    },
                ]
            },
        },
    ]

    parsed = hskr.parse_library_results(raw_results, now_utc=now)
    assert len(parsed) == 5
    by_id = {k["key_id"]: k for k in parsed}

    assert by_id["k1"]["is_revealed"] is False
    assert by_id["k1"]["is_expired"] is False
    assert by_id["k1"]["content_id"] == "ent-1"
    assert "redeemed_key_val" not in by_id["k1"]

    assert by_id["k2"]["is_expired"] is True
    assert by_id["k3"]["is_gift"] is True
    assert by_id["k4"]["is_revealed"] is True
    assert "redeemed_key_val" not in by_id["k4"]
    assert by_id["k5"]["key_type"] == "epic"


def test_match_ownership_exact_and_normalized():
    owned = {
        620: "Portal 2",
        400: "HALF-LIFE™ 2",
        105600: "Terraria",
    }
    assert hskr.match_ownership(owned, {"human_name": "Portal 2", "steam_app_id": None}, False) == (100, 620)
    assert hskr.match_ownership(owned, {"human_name": "Half-Life 2", "steam_app_id": None}, False) == (100, 400)
    assert hskr.match_ownership(owned, {"human_name": "Unrelated Name", "steam_app_id": 105600}, False) == (100, 105600)
    assert hskr.match_ownership(owned, {"human_name": "Completely Different Title", "steam_app_id": None}, False) == (0, None)


def test_valid_steam_key_and_redact():
    assert hskr.valid_steam_key("AAAAA-BBBBB-CCCCC") is True
    assert hskr.valid_steam_key("  AAAAA-BBBBB-CCCCC ") is True
    assert hskr.valid_steam_key("https://www.humblebundle.com/gift?key=abc") is False
    assert hskr.valid_steam_key("") is False

    redacted = hskr.redact_keys_in_text('{"keyFormatted":"AAAAA-BBBBB-CCCCC","key":"11111-22222-33333"}')
    assert "AAAAA-BBBBB-CCCCC" not in redacted
    assert "11111-22222-33333" not in redacted


def test_get_app_names_batches():
    sess = MagicMock()
    resp = MagicMock()
    resp.json.return_value = {
        "response": {
            "store_items": [
                {"appid": 440, "name": "Team Fortress 2"},
                {"appid": 620, "name": "Portal 2"},
            ]
        }
    }
    sess.get.return_value = resp

    names = hskr.get_app_names(sess, [440, 620], batch_size=2)
    assert names == {440: "Team Fortress 2", 620: "Portal 2"}
    assert sess.get.call_count == 1


def test_redeem_steam_success_and_error():
    sess = MagicMock()
    sess.cookies.get_dict.return_value = {"sessionid": "sess123"}

    ok_resp = MagicMock()
    ok_resp.json.return_value = {
        "success": 1,
        "purchase_receipt_info": {"line_items": [{"line_item_description": "Portal 2"}]},
    }
    sess.post.return_value = ok_resp
    assert hskr._redeem_steam(sess, "AAAAA-BBBBB-CCCCC") == 0

    owned_resp = MagicMock()
    owned_resp.json.return_value = {"success": 2, "purchase_result_details": 9}
    sess.post.return_value = owned_resp
    assert hskr._redeem_steam(sess, "AAAAA-BBBBB-CCCCC") == 9


def test_humble_cookie_cdp_roundtrip(tmp_path):
    cookie_file = tmp_path / ".humblecookies"
    driver = MagicMock()
    driver.execute_cdp_cmd.return_value = {
        "cookies": [
            {
                "name": "ory_session_abc123",
                "value": "secret-token",
                "domain": ".humblebundle.com",
                "path": "/",
                "expires": -1,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
                "session": True,
            },
            {
                "name": "cf_clearance",
                "value": "cf-val",
                "domain": ".humblebundle.com",
                "path": "/",
                "expires": 1900000000,
                "httpOnly": True,
                "secure": True,
            },
            {
                "name": "unrelated",
                "value": "skip",
                "domain": "example.com",
                "path": "/",
                "expires": 1900000000,
            },
        ]
    }

    assert hskr.export_humble_cookies(driver, str(cookie_file)) is True

    driver.execute_cdp_cmd.reset_mock()
    assert hskr.try_recover_humble_cookies(driver, str(cookie_file)) is True

    driver.execute_cdp_cmd.assert_called_once()
    cmd, payload = driver.execute_cdp_cmd.call_args[0]
    assert cmd == "Network.setCookies"
    restored = payload["cookies"]
    assert len(restored) == 2

    ory = next(c for c in restored if c["name"] == "ory_session_abc123")
    assert "expires" not in ory  # session cookie must not pass expires=-1
    assert ory["httpOnly"] is True
    assert ory["secure"] is True
    assert ory["sameSite"] == "Lax"

    cf = next(c for c in restored if c["name"] == "cf_clearance")
    assert cf["expires"] == 1900000000.0


def test_parse_library_results_strips_rsc_undefined_and_adds_url():
    raw_results = [
        {
            "id": "ent-99",
            "itemType": "content-entitlement",
            "productEntitlementId": "prod-99",
            "title": "Kingdom: Classic",
            "subTitle": "$undefined",
            "entitlements": {
                "keys": [
                    {
                        "id": "k99",
                        "title": "Kingdom: Classic",
                        "type": "steam",
                        "redeemedAt": "$undefined",
                        "unavailableAfter": "$undefined",
                    }
                ]
            },
        }
    ]
    parsed = hskr.parse_library_results(raw_results)
    assert len(parsed) == 1
    assert parsed[0]["bundle_name"] == "Kingdom: Classic"
    assert parsed[0]["is_revealed"] is False
    assert parsed[0]["humble_url"] == "https://www.humblebundle.com/home/library/content/ent-99"


def test_parse_args_limit():
    args = hskr.parse_args(["--mode", "2", "--limit", "1"])
    assert args.mode == "2"
    assert args.limit == 1
    with pytest.raises(SystemExit):
        hskr.parse_args(["--limit", "0"])


def test_export_mode_streams_and_respects_limit(tmp_path, monkeypatch):
    out_csv = tmp_path / "export.csv"
    answers = iter(["y", "n", "y", "y", "y", "n"])  # steam only, no revealed, yes unrevealed, reveal y+y, no steam check
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    monkeypatch.setattr(hskr, "cls", lambda: None)

    revealed_ids = []

    def fake_redeem(_driver, tpk):
        revealed_ids.append(tpk["key_id"])
        return "AAAAA-BBBBB-CCCCC"

    monkeypatch.setattr(hskr, "redeem_humble_key", fake_redeem)

    keys = [
        {
            "key_id": "k-expired",
            "human_name": "Expired Playtest",
            "bundle_name": "Choice",
            "key_type": "steam",
            "key_type_human_name": "steam",
            "is_revealed": False,
            "is_gift": False,
            "is_expired": True,
            "out_of_stock": False,
            "humble_url": "https://www.humblebundle.com/home/library/content/c0",
        },
        {
            "key_id": "k-first",
            "human_name": "First Active Game",
            "bundle_name": "Choice",
            "key_type": "steam",
            "key_type_human_name": "steam",
            "is_revealed": False,
            "is_gift": False,
            "is_expired": False,
            "out_of_stock": False,
            "humble_url": "https://www.humblebundle.com/home/library/content/c1",
        },
        {
            "key_id": "k-second",
            "human_name": "Second Active Game",
            "bundle_name": "Choice",
            "key_type": "steam",
            "key_type_human_name": "steam",
            "is_revealed": False,
            "is_gift": False,
            "is_expired": False,
            "out_of_stock": False,
            "humble_url": "https://www.humblebundle.com/home/library/content/c2",
        },
    ]

    hskr.export_mode(MagicMock(), keys, dry_run=False, limit=1, reveal_delay=0, output_filename=str(out_csv))

    # Should skip expired for reveal, reveal ONLY k-first, and stop before k-second
    assert revealed_ids == ["k-first"]
    text = out_csv.read_text(encoding="utf-8-sig")
    assert "First Active Game" in text
    assert "AAAAA-BBBBB-CCCCC" in text
    assert "Second Active Game" not in text


