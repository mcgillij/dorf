import aiohttp
import logging
import re
from typing import Dict, List, Tuple
from urllib.parse import quote_plus

import discord
from discord.ext import commands

from bot.constants import NEWS_DB
from bot.lms import summarize
from bot.scheduled_base import ScheduledTaskCog
from bot.tools.searxng_search import search_source
from bot.utilities import split_message

logger = logging.getLogger(__name__)


class NewsAgent(ScheduledTaskCog):
    def __init__(self, bot):
        super().__init__(bot, NEWS_DB)

    def _initialize_extra_tables(self):
        """News-specific tables (scheduled_tasks lives in the base)."""
        cursor = self.db.cursor()
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT NOT NULL,
            location TEXT,
            country TEXT
        )
        """)
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS preferences (
            user_id INTEGER,
            topic TEXT NOT NULL,
            source TEXT,
            FOREIGN KEY (user_id) REFERENCES users (user_id)
        )
        """)

    async def task_messages(self, user_id, task_name):
        preferences = await self.get_user_preferences(user_id)
        if preferences:
            results = await self.fetch_updates(preferences)
            summary = await summarize(str(results), None)
            response = self.prepare_response(task_name, results)
            for text in (f"Updates for task '{task_name}':\n{summary}", response):
                for chunk in split_message(text):
                    yield {"content": chunk}
        if self.has_location(user_id):
            yield {"embed": await self.fetch_weather_embed(user_id)}

    def has_location(self, user_id):
        return self.db.execute(
            "SELECT 1 FROM users WHERE user_id = ? AND location IS NOT NULL AND country IS NOT NULL",
            (user_id,),
        ).fetchone() is not None

    async def get_user_preferences(self, user_id: int) -> List[Tuple[str, str]]:
        cursor = self.db.cursor()
        cursor.execute(
            "SELECT topic, source FROM preferences WHERE user_id = ?",
            (user_id,),
        )
        preferences = cursor.fetchall()

        return preferences

    async def fetch_updates(
        self, preferences: List[Tuple[str, str]]
    ) -> List[Dict[str, str]]:
        results = []
        for topic, source in preferences:
            try:
                results.extend(await search_source(source, topic))
            except Exception as e:
                logger.error("news.fetch_failed error=%s", type(e).__name__)
        logger.debug("news.results count=%d", len(results))
        return results

    def prepare_response(self, task_name: str, results: List[Dict[str, str]]) -> str:
        if results:
            return "\n".join(
                [f"**{res['title']}**: <{res['url']}>" for res in results[:5]]
            )
        else:
            return f"No updates found for task '{task_name}'."

    @commands.command(name="add_task")
    async def add_task_command(self, ctx, task_name: str, interval: int):
        """Schedule news or weather with an interval in minutes."""
        user_id = ctx.author.id
        if not self.has_location(user_id) and not await self.get_user_preferences(user_id):
            await ctx.send("Set your location or add a news topic before scheduling updates.")
            return
        await self.schedule(ctx, task_name, interval)

    @commands.command(name="remove_task")
    async def remove_task_command(self, ctx, task_id: int):
        """Remove a scheduled task by ID."""
        await self.remove_schedule(ctx, task_id)

    @commands.command(name="list_tasks")
    async def list_tasks_command(self, ctx):
        """List your scheduled tasks."""
        await self.show_schedules(ctx)

    @commands.command(name="add_topic")
    async def add_topic(self, ctx, topic: str, source: str):
        """Add a topic and optional source to the user's preferences. format: <topic>:str <source>:str"""
        user_id = ctx.author.id
        username = ctx.author.name

        cursor = self.db.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO users (user_id, username) VALUES (?, ?)",
            (user_id, username),
        )
        cursor.execute(
            "INSERT INTO preferences (user_id, topic, source) VALUES (?, ?, ?)",
            (user_id, topic, source),
        )
        self.db.commit()

        await ctx.send(
            f"Added topic '{topic}' with source '{source or 'any'}' to your preferences."
        )

    @commands.command(name="list_topics")
    async def list_topics(self, ctx):
        """List all topics and sources in the user's preferences."""
        user_id = ctx.author.id
        cursor = self.db.cursor()
        cursor.execute(
            "SELECT topic, source FROM preferences WHERE user_id = ?", (user_id,)
        )
        preferences = cursor.fetchall()

        if preferences:
            response = "\n".join(
                [
                    f"Topic: {topic}, Source: {source or 'any'}"
                    for topic, source in preferences
                ]
            )
        else:
            response = "You have no topics in your preferences."

        for chunk in split_message(response):
            await ctx.send(chunk)

    @commands.command(name="news")
    async def news(self, ctx):
        """Search for news articles based on your preferences."""
        user_preferences = await self.get_user_preferences(ctx.author.id)

        if not user_preferences:
            await ctx.send("No preferences found. Please set your preferences first.")
            return

        await ctx.send("Searching for news for you based on your preferences.")

        results = await self.fetch_updates(user_preferences)

        if results:
            response = "\n".join(
                [f"**{res['title']}**: {res['url']}" for res in results[:5]]
            )
        else:
            response = "No results found."

        for chunk in split_message(response):
            await ctx.send(chunk)

    @commands.command(name="update_location")
    async def update_location(self, ctx, location: str, country: str):
        """Update the user's location. format: <location>:str <country>:str"""
        user_id = ctx.author.id
        username = ctx.author.name
        # These strings are later interpolated into the wttr.in URL — reject
        # anything that could inject query/path characters.
        allowed = re.compile(r"^[\w\s,.'()\-]+$", re.UNICODE)
        if not allowed.fullmatch(location) or not allowed.fullmatch(country):
            await ctx.send(
                "Location/country may only contain letters, numbers, spaces, "
                "and , . ' ( ) - _ characters."
            )
            return
        cursor = self.db.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO users (user_id, username) VALUES (?, ?)",
            (user_id, username),
        )
        cursor.execute(
            "UPDATE users SET location = ?, country = ? WHERE user_id = ?",
            (location, country, user_id),
        )
        self.db.commit()

        await ctx.send(
            f"Your location has been updated to '{location}', and country={country}."
        )

    @commands.command(name="get_weather")
    async def get_weather(self, ctx):
        """Fetch the weather based on the user's location."""
        user_id = ctx.author.id
        try:
            weather_embed = await self.fetch_weather_embed(user_id)
            await ctx.send(embed=weather_embed)
        except ValueError as e:
            await ctx.send(str(e))
        except Exception:
            await ctx.send("Failed to fetch weather data. Please try again later.")

    async def fetch_weather_embed(self, user_id: int) -> discord.Embed:
        """Fetch weather data and return a Discord embed."""
        cursor = self.db.cursor()
        cursor.execute(
            "SELECT location, country FROM users WHERE user_id = ?", (user_id,)
        )
        result = cursor.fetchone()

        if not result or not result[0]:
            raise ValueError(
                "You need to set your location first using the `update_location` command."
            )

        location, country = result
        # quote_plus encodes the space between location and country and
        # neutralizes any leftovers; explicit timeout instead of aiohttp's
        # 300s default.
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30)
        ) as session:
            async with session.get(
                f"https://wttr.in/{quote_plus(f'{location} {country}')}?format=j1"
            ) as response:
                if response.status != 200:
                    raise Exception("Failed to fetch weather data.")

                weather_data = await response.json()
                current = weather_data["current_condition"][0]
                nearest_area = weather_data["nearest_area"][0]

                embed = discord.Embed(
                    title=f"Weather in {nearest_area['areaName'][0]['value']}, {nearest_area['country'][0]['value']}",
                    description=current["weatherDesc"][0]["value"],
                    color=discord.Color.blue(),
                )
                embed.add_field(
                    name="Temperature",
                    value=f"{current['temp_C']}°C / {current['temp_F']}°F",
                    inline=True,
                )
                embed.add_field(
                    name="Feels Like",
                    value=f"{current['FeelsLikeC']}°C / {current['FeelsLikeF']}°F",
                    inline=True,
                )
                embed.add_field(
                    name="Humidity", value=f"{current['humidity']}%", inline=True
                )
                embed.add_field(
                    name="Wind",
                    value=f"{current['windspeedKmph']} km/h ({current['winddir16Point']})",
                    inline=True,
                )
                embed.add_field(
                    name="Pressure", value=f"{current['pressure']} hPa", inline=True
                )
                embed.add_field(
                    name="Visibility", value=f"{current['visibility']} km", inline=True
                )
                embed.set_footer(text=f"Last updated: {current['localObsDateTime']}")

                return embed


async def setup(bot):
    await bot.add_cog(NewsAgent(bot))
    logger.info("NewsAgent cog loaded.")
