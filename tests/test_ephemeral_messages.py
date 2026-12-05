import unittest

from telegram_bot.ephemeral import edit_group_ephemeral, send_group_ephemeral


class FakeBot:
    def __init__(self, result=None):
        self.result = result or {}
        self.calls = []

    async def _post(self, endpoint, data):
        self.calls.append((endpoint, data))
        return self.result


class EphemeralMessageTests(unittest.IsolatedAsyncioTestCase):
    async def test_sends_only_to_receiver_inside_original_group(self):
        bot = FakeBot({"ephemeral_message_id": 812})
        result = await send_group_ephemeral(bot, -100987654, 202, "Question")
        self.assertEqual(result, 812)
        endpoint, payload = bot.calls[0]
        self.assertEqual(endpoint, "sendMessage")
        self.assertEqual(payload["chat_id"], -100987654)
        self.assertEqual(payload["receiver_user_id"], 202)
        self.assertNotEqual(payload["chat_id"], 202)

    async def test_edits_the_receivers_ephemeral_group_message(self):
        bot = FakeBot({"ok": True})
        await edit_group_ephemeral(bot, -100987654, 202, 812, "Next question")
        endpoint, payload = bot.calls[0]
        self.assertEqual(endpoint, "editEphemeralMessageText")
        self.assertEqual(payload["chat_id"], -100987654)
        self.assertEqual(payload["receiver_user_id"], 202)
        self.assertEqual(payload["ephemeral_message_id"], 812)

    async def test_rejects_private_chat_targets(self):
        with self.assertRaises(ValueError):
            await send_group_ephemeral(FakeBot({"ephemeral_message_id": 2}), 202, 202, "No")

    async def test_requires_telegram_ephemeral_id(self):
        with self.assertRaises(RuntimeError):
            await send_group_ephemeral(FakeBot({"message_id": 0}), -100987654, 202, "Missing ID")


if __name__ == "__main__":
    unittest.main(verbosity=2)
