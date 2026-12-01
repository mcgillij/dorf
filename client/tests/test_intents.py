from bot.tools.intents import uses_tools


def test_matches_service_questions():
    for message in (
        "how are my services doing",
        "is docker running",
        "what's running on ymir",
        "container status on ryzen",
        "how is the stack doing",
        "is the server up",
        "what's the uptime on jellyfin",
    ):
        assert uses_tools(message), message


def test_matches_datetime_questions():
    for message in (
        "what day is it",
        "what time is it",
        "what's the date today",
        "what month is it",
        "hey what's the time",
    ):
        assert uses_tools(message), message


def test_matches_weather_disk_and_tailscale_questions():
    for message in (
        "what's the weather like",
        "is it raining",
        "how cold is it outside",
        "how much disk space is left",
        "check the disk usage on ryzen",
        "tailscale status",
        "who's offline on the tailnet",
    ):
        assert uses_tools(message), message


def test_ignores_normal_chat():
    for message in (
        "tell me about the birthright setting",
        "what's a good recipe for chili",
        "thank you for your help",
        "write a poem about dwarves",
        "how do I make sourdough",
    ):
        assert not uses_tools(message), message
