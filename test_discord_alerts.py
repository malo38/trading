import asyncio
import json
import os
import unittest

import discord
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("DISCORD_SIGNALS_CHANNEL_ID", "1")

from discord_app import (DAY_ENDED, LIVE_FIELD, UNAVAILABLE, WeatherBot, alert_embed, alert_metadata, inspect_city, record_results,
                        signal_already_published)
from position_ui import AlertView
from weather_strategy import CITIES, market_date


class AlertTests(unittest.TestCase):
    def test_ensemble_prices_selected_side_in_alert_and_rejects_expensive_depth(self):
        now = datetime(2026, 12, 13, 0, tzinfo=timezone.utc)
        market = {"id": "case-14", "groupItemTitle": "14°C", "closed": False,
                  "acceptingOrders": True, "resolutionStatus": "active",
                  "outcomes": '["Yes", "No"]', "clobTokenIds": '["123", "456"]'}
        event = {"slug": "test", "markets": [market]}
        high = {"time": now.isoformat(), "temperature": Decimal("12")}
        market["feesEnabled"] = False
        book_quote = {"yes": Decimal("0.32"), "yes_ask": Decimal("0.33"),
                      "no_ask": Decimal("0.69"), "tick": Decimal("0.01"), "timestamp": now}
        def book(session, token):
            price = "0.33" if token == "123" else "0.80"
            return {"asset_id": token, "tick_size": "0.01", "asks": [{"price": price, "size": "50"}]}
        with (patch("discord_app.fetch_event", return_value=event),
              patch("discord_app.city_evidence", return_value=(high, {14: 18, 15: 22})),
              patch("discord_app.market_books", return_value={t: book(None, t) for t in ("123", "456")}),
              patch("discord_app.market_quote", return_value=book_quote)):
            found, statuses = inspect_city(CITIES[0], now)
            self.assertIn("🟢 Dans la limite", statuses["123"])
            self.assertIn("🔴 Trop cher", statuses["456"])
            # Cheap first level, affordable average, but the last part is above the 40-cent cap.
            split = {"asset_id": "123", "tick_size": "0.01", "asks": [
                {"price": "0.32", "size": "14"}, {"price": "0.41", "size": "10"}]}
            with patch("discord_app.market_books", return_value={"123": split, "456": book(None, "456")}):
                candidates, prices = inspect_city(CITIES[0], now)
                self.assertFalse(candidates)
                self.assertIn("Trop cher", prices["123"])
                self.assertIn("jusqu’à 41¢", prices["123"])
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["kind"], "forecast")
        self.assertEqual(alert_metadata(found[0])[1]["signal_peak"], 15)
        embed = alert_embed(found[0]).to_dict()
        self.assertIn("PRÉVISION", embed["title"])
        self.assertIn("pas une certitude", embed["description"])
        self.assertIn("33", embed["fields"][3]["value"])
        self.assertIn("45 %", embed["fields"][0]["value"])
        self.assertIn("40.00 ¢", embed["fields"][0]["value"])

    def test_single_forecast_alert_even_after_restart_and_price_change(self):
        day = datetime.now(timezone.utc).date().isoformat()
        def candidate(market_id, title, side, edge):
            return {"kind": "forecast", "city": "Madrid", "day": day, "signal_peak": 12,
                    "side": side, "net_edge": Decimal(edge), "event": {"slug": "event"},
                    "quote": {"average_price": Decimal("0.30")},
                    "displayed": {"timestamp": datetime.now(timezone.utc)},
                    "value": {"probability": Decimal("0.5"), "price_limit": Decimal("0.45"),
                              "hits": 20, "members": 40, "margin": Decimal("0.05")},
                    "market": {"id": market_id, "groupItemTitle": title, "clobTokenIds": '["11","22"]'}}
        yes = candidate("a", "12°C", "OUI", "0.12")
        no = candidate("b", "13°C", "NON", "0.16")

        async def scan(state):
            bot = Mock(state=state, lock=asyncio.Lock(), is_closed=Mock(side_effect=[False, True]))
            channel = AsyncMock()
            channel.send.return_value = Mock(id=32, created_at=datetime.now(timezone.utc))
            bot.channel = AsyncMock(return_value=channel)
            bot.refresh_alert_prices = AsyncMock()
            with (patch("discord_app.CITIES", [CITIES[-1]]),
                  patch("discord_app.inspect_city", return_value=([yes, no], {})),
                  patch("discord_app.alert_embed"), patch("discord_app.save_state"),
                  patch("discord_app.asyncio.sleep", new_callable=AsyncMock)):
                await WeatherBot.scan_loop(bot)
            return channel.send.await_count
        state = {"sent": []}
        self.assertEqual(asyncio.run(scan(state)), 1)
        self.assertEqual(list(state["alerts"]), ["f-b"])  # Higher edge wins, even when presented second.
        persisted = json.loads(json.dumps(state))
        yes["net_edge"] = Decimal("0.20")
        self.assertEqual(asyncio.run(scan(persisted)), 0)
        yes["signal_peak"] = no["signal_peak"] = 14
        self.assertEqual(asyncio.run(scan(persisted)), 1)

    def test_old_alerts_and_independent_weather_signals(self):
        candidate = {"kind": "forecast", "city": "Paris", "day": "2026-12-13", "signal_peak": 12}
        old = {"kind": "forecast", "city": "Paris", "day": "2026-12-13", "message_id": 1}
        self.assertTrue(signal_already_published(candidate, [old]))
        self.assertTrue(signal_already_published(candidate, [dict(old, forecast_temp="12.2")]))
        for different in ({"message_id": None}, {"city": "Madrid"}, {"day": "2026-12-12"},
                          {"kind": "confirmed"}, {"signal_peak": 14}):
            self.assertFalse(signal_already_published(candidate, [dict(old, **different)]))

    def test_observed_top_bracket_requires_reached_threshold_and_prices_yes(self):
        now = datetime(2026, 12, 13, 9, tzinfo=timezone.utc)
        market = {"id": "42", "feesEnabled": False, "groupItemTitle": "15°C or higher", "acceptingOrders": True,
                  "outcomes": '["Yes", "No"]', "clobTokenIds": '["123", "456"]'}
        quote = {"average_price": Decimal("0.90"), "cost_usdc": Decimal("5"), "payout_usdc": Decimal("5.52"), "levels": [(Decimal("0.90"), 6)],
                 "shares": Decimal("5.56"), "fee_usdc": Decimal("0.001")}
        displayed = {"yes": Decimal("0.90"), "tick": Decimal("0.01"), "yes_ask": Decimal("0.90"),
                     "no_ask": None, "timestamp": now}
        with (patch("discord_app.fetch_event", return_value={"markets": [market], "slug": "event"}),
              patch("discord_app.verified_source"), patch("discord_app.metar_text") as metar,
              patch("discord_app.market_books", return_value={t: {"tick_size": "0.01"} for t in ("123", "456")}),
              patch("discord_app.quote_buy", return_value=quote) as buy,
              patch("discord_app.market_quote", return_value=displayed)):
            metar.return_value = "RJTT 130900Z 00000KT 15/01 RMK T01440010"
            self.assertEqual(inspect_city(CITIES[0], now)[0], [])
            buy.assert_not_called()
            metar.return_value = "RJTT 130900Z 00000KT 15/01 RMK T01450010"
            (found,), _ = inspect_city(CITIES[0], now)
            self.assertEqual(buy.call_args.args[1], "123")
            self.assertIn("OUI sur 15°C or higher", alert_embed(found).title)
            key, record = alert_metadata(found)
            self.assertEqual((key, record["token"], record["quoted_price"], record["max_temp"]),
                             ("c-42", "123", "0.90", "14.5"))
            buy.return_value = None
            self.assertEqual(inspect_city(CITIES[0], now)[0], [])

    def test_bilan_counts_published_alerts_and_only_my_closed_sales(self):
        alert = {"city": "Madrid", "side": "OUI", "market_title": "15°C or higher", "kind": "confirmed",
                 "market_id": "42", "message_id": 300, "quoted_price": "0.81"}
        opposite = dict(alert, side="NON", kind="forecast", message_id=301)
        pending = dict(alert, market_id="43", message_id=302)
        unpublished = dict(alert, message_id=None)
        alerts = {"c-42": alert, "f-42": opposite, "c-43": pending, "draft": unpublished}
        event = {"markets": [{"id": 42, "closed": True, "resolutionStatus": "resolved", "outcomePrices": '["1","0"]'},
                             {"id": 43, "closed": True, "outcomePrices": '["1","0"]'}]}
        sale = {"status": "closed", "owner_id": 1, "actual_proceeds_usdc": "4.20", "amount_usdc": "5"}
        state = {"alerts": alerts, "choices": {"1:c-42": "skipped"},
                 "positions": {"mine": sale, "open": dict(sale, status="open"), "other": dict(sale, owner_id=2)}}
        self.assertTrue(record_results([alert, opposite, pending], event))
        self.assertFalse(record_results([alert, opposite, pending], event))
        self.assertNotIn("won", pending)

        async def click():
            view = AlertView(Mock(state=state), "c-42")
            button = next(item for item in view.children if item.label == "Bilan")
            interaction = Mock(user=Mock(id=1), response=AsyncMock())
            await button.callback(interaction)
            response = interaction.response.send_message.await_args
            self.assertTrue(response.kwargs["ephemeral"])
            return response.args[0]
        summary = asyncio.run(click())
        for expected in ("81.00 ¢", "Relevés · Réussites : 1 · Échecs : 0 · En attente : 1",
                         "Prévisions · Réussites : 0 · Échecs : 1", "-0.80 USDC"):
            self.assertIn(expected, summary)

    def test_restore_changes_existing_cards_once_and_keeps_archived_quotes(self):
        old = discord.Embed(title="🌡️ RELEVÉ · Madrid · OUI sur 15°C or higher")
        old.add_field(name="Cotes Polymarket", value="Case : **73 %**")
        records = {
            "c-1": {"city": "Madrid", "side": "OUI", "market_title": "15°C or higher",
                    "kind": "confirmed", "message_id": 1, "original_embed": old.to_dict()},
            "f-2": {"city": "Madrid", "side": "NON", "market_title": "13°C", "kind": "forecast",
                    "event_slug": "example", "message_id": 2, "quoted_price": "0.36",
                    "quoted_at": "2026-12-13T10:00:00+00:00", "max_temp": "11", "max_time": None,
                    "probability": "0.82", "price_limit": "0.76", "margin": "0.05", "hits": 33, "members": 40}}
        async def run():
            messages = []
            for key, record in records.items():
                embed = discord.Embed(title=f"{'🌡️ RELEVÉ' if key == 'c-1' else '🔭 PRÉVISION'} · Madrid · "
                                            f"{record['side']} sur {record['market_title']}")
                embed.set_footer(text="Pari du 13/12" if key == "c-1" else "Prix du 13/12")
                msg = Mock(id=record["message_id"], author=Mock(id=9), created_at=datetime.now(timezone.utc),
                           embeds=[embed], components=[], edit=AsyncMock())
                messages.append(msg)
            async def history(limit):
                for msg in messages:
                    yield msg
            channel = Mock(history=history, send=AsyncMock())
            bot = Mock(state={"alerts": records}, user=Mock(id=9), channel=AsyncMock(return_value=channel))
            with patch("discord_app.save_state"), patch("discord_app.fetch_event", side_effect=AssertionError):
                self.assertTrue(await WeatherBot.backfill_recent_alerts(bot, limit=None))
                for msg in messages:
                    changes = msg.edit.await_args.kwargs
                    view = changes["view"]
                    self.assertEqual([b.label for b in view.children],
                                     ["Oui, je l'ai prise", "Non, je passe", "Bilan", "Chances et prix max"])
                    msg.components = [Mock(children=view.children)]
                    msg.embeds = [changes["embed"]]
                self.assertEqual(messages[0].embeds[0].to_dict(), old.to_dict())
                fields = {f.name: f.value for f in messages[1].embeds[0].fields}
                self.assertIn("76.00 ¢", fields["Estimation du NON"])
                self.assertIn("non archivées", fields["Cotes Polymarket"])
                self.assertIn("36.0 ¢", fields["Prix d'achat du NON"])
                self.assertNotIn("gain théorique", fields["Prix d'achat du NON"])
                self.assertTrue(await WeatherBot.backfill_recent_alerts(bot))
                for msg in messages:
                    msg.edit.assert_awaited_once()
                channel.send.assert_not_awaited()
        asyncio.run(run())

    def test_live_edits_reuse_message_recover_from_outage_and_expire(self):
        async def run():
            now = datetime.now(timezone.utc)
            today = market_date(CITIES[-1], now)
            alert = {"day": today.isoformat(), "city_slug": "madrid", "message_id": 25,
                     "token": "13", "quoted_price": "0.12"}
            original = discord.Embed(title="PRÉVISION · Madrid")
            original.add_field(name="Cotes Polymarket", value="12 ¢")
            edit = AsyncMock()
            channel = Mock(fetch_message=AsyncMock(return_value=Mock(embeds=[original])),
                           get_partial_message=Mock(return_value=Mock(edit=edit)), send=AsyncMock())
            bot = Mock(state={"alerts": {"f-13": alert}}, live_cards={}, channel=AsyncMock(return_value=channel))

            async def refresh(seconds, prices):
                await WeatherBot.refresh_alert_prices(bot, prices, now + timedelta(seconds=seconds))

            with patch("discord_app.save_state"):
                await refresh(0, {"13": "🟢 Dans la limite"})
                await refresh(30, {"13": "🟢 Dans la limite"})
                edit.assert_awaited_once()
                await refresh(120, {"13": "🟢 Dans la limite"})
                await refresh(150, {"13": "🔴 Trop cher"})
                await refresh(180, {})
                card = edit.await_args.kwargs["embed"]
                self.assertIn(UNAVAILABLE, card.fields[0].value)
                self.assertNotIn("view", edit.await_args.kwargs)
                self.assertEqual(card.fields[1].name, "Cotes Polymarket à l’envoi")
                self.assertEqual(card.fields[1].value, "12 ¢")
                channel.fetch_message.assert_awaited_once_with(25)
                bot.live_cards.clear()
                channel.fetch_message.return_value = Mock(embeds=[card])
                await refresh(210, {"13": "🟢 Dans la limite"})
                self.assertEqual([f.name for f in edit.await_args.kwargs["embed"].fields],
                                 [LIVE_FIELD, "Cotes Polymarket à l’envoi"])
                alert["day"] = (today - timedelta(days=1)).isoformat()
                await refresh(240, {})
                self.assertEqual(edit.await_args.kwargs["embed"].fields[0].value, DAY_ENDED)
                count = edit.await_count
                await refresh(270, {})
                self.assertEqual(edit.await_count, count)
                self.assertEqual(alert["quoted_price"], "0.12")
                channel.send.assert_not_awaited()
        asyncio.run(run())

    def test_forecast_outage_does_not_hide_confirmed_case(self):
        now = datetime(2026, 12, 13, 9, tzinfo=timezone.utc)
        market = {"id": "case-12", "feesEnabled": False, "groupItemTitle": "12°C", "closed": False,
                  "acceptingOrders": True, "resolutionStatus": "active",
                  "outcomes": '["Yes", "No"]', "clobTokenIds": '["123", "456"]'}
        report = {"time": now.isoformat(), "temperature": Decimal("13.8")}
        displayed = {"yes": Decimal("0.01"), "yes_ask": Decimal("0.02"),
                     "no_ask": Decimal("0.99"), "tick": Decimal("0.01"), "timestamp": now}
        quote = {"average_price": Decimal("0.99"), "cost_usdc": Decimal("5"),
                 "payout_usdc": Decimal("5.05"), "levels": [(Decimal("0.99"), 6)],
                 "shares": Decimal("5.05"), "fee_usdc": Decimal("0")}
        with (patch("discord_app.fetch_event", return_value={"slug": "test", "markets": [market]}),
              patch("discord_app.verified_source", return_value="https://aviationweather.gov/api/data/metar"),
              patch("discord_app.metar_text", return_value=""),
              patch("discord_app.parse_reports", return_value=[report]),
              patch("discord_app.quote_buy", return_value=quote),
              patch("discord_app.market_quote", return_value=displayed),
              patch("discord_app.market_books", return_value={t: {"tick_size": "0.01"} for t in ("123", "456")}),
              patch("discord_app.ensemble", side_effect=ValueError("offline"))):
            found, statuses = inspect_city(CITIES[0], now)
        self.assertEqual([item["kind"] for item in found], ["confirmed"])


if __name__ == "__main__":
    unittest.main()
