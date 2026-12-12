import asyncio

from bot.utilities import postprocess_mentions, preprocess_mentions


def test_mentions_round_trip_and_mixed_model_output():
    text, mapping = asyncio.run(preprocess_mentions(None, "<@123> <@!456> <@123>"))
    assert text == "{{user1}} {{user2}} {{user3}}"
    response = text + " @123 @456 <@123> <@!456> {{user1}} @999 <@999> {{user4}}"
    expected = "<@123> <@456> <@123> <@123> <@456> <@123> <@!456> <@123> @999 <@999> {{user4}}"

    restored = asyncio.run(postprocess_mentions(None, response, mapping))

    assert restored == expected
    assert asyncio.run(postprocess_mentions(None, restored, mapping)) == expected
