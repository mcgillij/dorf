import aiohttp
import asyncio
import logging
from typing import Dict, List, Tuple
from urllib.parse import quote_plus

import discord
from discord import app_commands
from discord.ext import commands

from bot import preferences as preference_store
from bot.constants import NEWS_DB
from bot.lms import summarize
from bot.migrations import NEWS_DB_MIGRATIONS
from bot.scheduled_base import ScheduledTaskCog
from bot.slash import (
    filter_choices,
    filter_int_choices,
    interaction_user_id,
    maybe_defer,
    respond_autocomplete,
)
from bot.tools.searxng_search import search_source
from bot.utilities import split_message

logger = logging.getLogger(__name__)


def build_weather_embed(weather_data: dict, units: str = "metric") -> discord.Embed:
    """Build the weather embed with the preferred unit shown first."""
    current = weather_data["current_condition"][0]
    nearest_area = weather_data["nearest_area"][0]
    imperial = units == "imperial"
    if imperial:
        temperature = f"{current.get('temp_F', '?')}°F / {current.get('temp_C', '?')}°C"
        feels_like = (
            f"{current.get('FeelsLikeF', '?')}°F / "
            f"{current.get('FeelsLikeC', '?')}°C"
        )
        wind = (
            f"{current.get('windspeedMiles', '?')} mph "
            f"({current.get('winddir16Point', '?')})"
        )
    else:
        temperature = f"{current.get('temp_C', '?')}°C / {current.get('temp_F', '?')}°F"
        feels_like = (
            f"{current.get('FeelsLikeC', '?')}°C / "
            f"{current.get('FeelsLikeF', '?')}°F"
        )
        wind = (
            f"{current.get('windspeedKmph', '?')} km/h "
            f"({current.get('winddir16Point', '?')})"
        )
    embed = discord.Embed(
        title=(
            f"Weather in {nearest_area['areaName'][0]['value']}, "
            f"{nearest_area['country'][0]['value']}"
        ),
        description=current["weatherDesc"][0]["value"],
        color=discord.Color.blue(),
    )
    embed.add_field(name="Temperature", value=temperature, inline=True)
    embed.add_field(name="Feels Like", value=feels_like, inline=True)
    embed.add_field(
        name="Humidity", value=f"{current['humidity']}%", inline=True
    )
    embed.add_field(name="Wind", value=wind, inline=True)
    embed.add_field(
        name="Pressure", value=f"{current['pressure']} hPa", inline=True
    )
    embed.add_field(
        name="Visibility", value=f"{current['visibility']} km", inline=True
    )
    embed.set_footer(text=f"Last updated: {current['localObsDateTime']}")
    return embed


class NewsAgent(ScheduledTaskCog):
    DB_NAME = "news_agent.db"
    MIGRATIONS = NEWS_DB_MIGRATIONS
    MAX_TOPICS_PER_USER = 10

    def __init__(self, bot):
        super().__init__(bot, NEWS_DB)

    async def task_messages(self, user_id, task_name):
        topics = await self.get_user_preferences(user_id)
        if topics:
            results = await self.fetch_updates(topics)
            summary = await summarize(str(results), None)
            response = self.prepare_response(task_name, results)
            for text in (f"Updates for task '{task_name}':\n{summary}", response):
                for chunk in split_message(text):
                    yield {"content": chunk}
        if self.has_location(user_id):
            yield {"embed": await self.fetch_weather_embed(user_id)}

    def has_location(self, user_id):
        try:
            prefs = preference_store.get_preferences(
                user_id, news_db_path=self.db_path
            )
            if prefs.location and prefs.country:
                return True
        except Exception as exc:
            logger.warning(
                "news.preferences_read_failed error=%s", type(exc).__name__
            )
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

    @commands.hybrid_command(
        name="add_task",
        description="Schedule news or weather with an interval in minutes.",
    )
    async def add_task_command(self, ctx, task_name: str, interval: int):
        """Schedule news or weather with an interval in minutes.

        Example: `#add_task sports 30`
        """
        user_id = ctx.author.id
        if not self.has_location(user_id) and not await self.get_user_preferences(user_id):
            await ctx.send("Set your location or add a news topic before scheduling updates.")
            return
        await self.schedule(ctx, task_name, interval)

    @commands.hybrid_command(
        name="remove_task",
        description="Remove a scheduled task by ID.",
    )
    async def remove_task_command(self, ctx, task_id: int):
        """Remove a scheduled task by ID.

        Example: `#remove_task 2`
        """
        await self.remove_schedule(ctx, task_id)

    @commands.hybrid_command(
        name="list_tasks",
        description="List your scheduled tasks with status, next run, and target.",
    )
    async def list_tasks_command(self, ctx):
        """List your scheduled tasks with status, next run, and target.

        Example: `#list_tasks`
        """
        await self.show_schedules(ctx)

    @commands.hybrid_command(
        name="add_topic",
        description="Add a topic and optional source to your news preferences.",
    )
    @app_commands.describe(topic="news topic", source="optional source domain")
    async def add_topic(self, ctx, topic: str, source: str = ""):
        """Add a topic and optional source to your news preferences.

        Examples:
            `#add_topic cycling`
            `#add_topic cycling example.org`
        """
        user_id = ctx.author.id
        username = ctx.author.name
        topic = (topic or "").strip()
        source = (source or "").strip()
        if not topic:
            await ctx.send("Please provide a topic name.")
            return

        cursor = self.db.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO users (user_id, username) VALUES (?, ?)",
            (user_id, username),
        )
        rows = cursor.execute(
            "SELECT topic, source FROM preferences WHERE user_id = ?", (user_id,)
        ).fetchall()
        key = (topic.casefold(), source.casefold())
        for existing_topic, existing_source in rows:
            existing_key = (
                str(existing_topic).strip().casefold(),
                str(existing_source or "").strip().casefold(),
            )
            if existing_key == key:
                self.db.commit()
                await ctx.send(
                    f"Topic '{topic}' with source '{source or 'any'}' "
                    "is already in your preferences."
                )
                return
        if len(rows) >= self.MAX_TOPICS_PER_USER:
            self.db.commit()
            await ctx.send(
                f"You can have at most {self.MAX_TOPICS_PER_USER} topics. "
                "Remove one with `remove_topic` or clear them with `clear_topics`."
            )
            return

        cursor.execute(
            "INSERT INTO preferences (user_id, topic, source) VALUES (?, ?, ?)",
            (user_id, topic, source),
        )
        self.db.commit()

        await ctx.send(
            f"Added topic '{topic}' with source '{source or 'any'}' to your preferences."
        )

    @commands.hybrid_command(
        name="list_topics",
        description="List your news topics and their sources, numbered for removal.",
    )
    async def list_topics(self, ctx):
        """List your news topics and their sources, numbered for removal.

        Example: `#list_topics`
        """
        user_id = ctx.author.id
        preferences = self.db.execute(
            "SELECT topic, source FROM preferences WHERE user_id = ? ORDER BY rowid",
            (user_id,),
        ).fetchall()

        if preferences:
            response = "\n".join(
                [
                    f"{index}. Topic: {topic}, Source: {source or 'any'}"
                    for index, (topic, source) in enumerate(preferences, start=1)
                ]
            )
        else:
            response = "You have no topics in your preferences."

        for chunk in split_message(response):
            await ctx.send(chunk)

    @commands.hybrid_command(
        name="remove_topic",
        description="Remove one of your news topics by name, name+source, or list number.",
    )
    @app_commands.describe(topic="topic name or list number", source="optional source domain")
    async def remove_topic(self, ctx, topic: str = "", source: str = ""):
        """Remove one of your news topics by name, name+source, or list number.

        Examples:
            `#remove_topic cycling`
            `#remove_topic cycling example.org`
            `#remove_topic 2`
        """
        user_id = ctx.author.id
        query = (topic or "").strip()
        wanted_source = (source or "").strip()
        if not query:
            await ctx.send("Usage: `remove_topic <topic|number> [source]`.")
            return
        rows = self.db.execute(
            "SELECT rowid, topic, source FROM preferences "
            "WHERE user_id = ? ORDER BY rowid",
            (user_id,),
        ).fetchall()
        if not rows:
            await ctx.send("You have no topics in your preferences.")
            return

        if query.isdigit() and not wanted_source:
            index = int(query)
            if not 1 <= index <= len(rows):
                await ctx.send(
                    f"There is no topic number {index}. "
                    "Use `list_topics` to see your numbered topics."
                )
                return
            rowid, matched_topic, matched_source = rows[index - 1]
            with self.db:
                self.db.execute(
                    "DELETE FROM preferences WHERE user_id = ? AND rowid = ?",
                    (user_id, rowid),
                )
            await ctx.send(
                f"Removed topic '{matched_topic}' "
                f"(source: {matched_source or 'any'})."
            )
            return

        topic_key = query.casefold()
        if wanted_source:
            source_key = wanted_source.casefold()
            matches = [
                row
                for row in rows
                if str(row[1]).strip().casefold() == topic_key
                and str(row[2] or "").strip().casefold() == source_key
            ]
        else:
            matches = [
                row for row in rows if str(row[1]).strip().casefold() == topic_key
            ]
        if not matches:
            await ctx.send(
                f"No topic matching '{query}' was found. "
                "Use `list_topics` to see your topics."
            )
            return
        if not wanted_source:
            distinct_sources = {
                str(row[2] or "").strip().casefold(): str(row[2] or "").strip()
                for row in matches
            }
            if len(distinct_sources) > 1:
                options = ", ".join(
                    f"`{label or 'any'}`" for label in distinct_sources.values()
                )
                await ctx.send(
                    f"Topic '{query}' has multiple sources ({options}). "
                    "Specify a source or use the number from `list_topics`."
                )
                return
        rowids = [row[0] for row in matches]
        placeholders = ",".join("?" for _ in rowids)
        with self.db:
            self.db.execute(
                f"DELETE FROM preferences WHERE user_id = ? AND rowid IN ({placeholders})",
                (user_id, *rowids),
            )
        matched_topic = matches[0][1]
        matched_source = matches[0][2]
        await ctx.send(
            f"Removed topic '{matched_topic}' (source: {matched_source or 'any'})."
        )

    @commands.hybrid_command(
        name="clear_topics",
        description="Remove all of your news topics.",
    )
    @app_commands.describe(confirmation="type confirm to clear all topics")
    async def clear_topics(self, ctx, confirmation: str = ""):
        """Remove all of your news topics.

        Examples:
            `#clear_topics`
            `#clear_topics confirm`
        """
        if confirmation and confirmation.strip().casefold() not in {"confirm", "yes"}:
            await ctx.send(
                "Usage: `clear_topics` to remove all your topics, or "
                "`clear_topics confirm`."
            )
            return
        user_id = ctx.author.id
        with self.db:
            removed = self.db.execute(
                "DELETE FROM preferences WHERE user_id = ?", (user_id,)
            ).rowcount
        if removed:
            noun = "topic" if removed == 1 else "topics"
            await ctx.send(f"Removed {removed} {noun} from your preferences.")
        else:
            await ctx.send("You have no topics in your preferences.")

    @commands.hybrid_command(
        name="news",
        description="Search for news articles based on your preferences.",
    )
    async def news(self, ctx):
        """Search for news articles based on your preferences."""
        await maybe_defer(ctx)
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

    @commands.hybrid_command(
        name="update_location",
        description="Update your saved weather location and country.",
    )
    async def update_location(self, ctx, location: str, country: str):
        """Update the user's location. format: <location>:str <country>:str"""
        user_id = ctx.author.id
        username = ctx.author.name
        # These strings are later interpolated into the wttr.in URL — reject
        # anything that could inject query/path characters.
        try:
            location = preference_store.validate_location(location, allow_empty=False)
            country = preference_store.validate_country(country, allow_empty=False)
        except ValueError:
            await ctx.send(preference_store.LOCATION_ERROR)
            return
        try:
            await asyncio.to_thread(
                preference_store.set_preferences,
                user_id,
                location=location,
                country=country,
            )
        except Exception as exc:
            logger.warning(
                "news.preferences_write_failed error=%s", type(exc).__name__
            )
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

    @commands.hybrid_command(
        name="get_weather",
        description="Fetch the weather based on your saved location.",
    )
    async def get_weather(self, ctx):
        """Fetch the weather based on the user's location."""
        await maybe_defer(ctx)
        user_id = ctx.author.id
        try:
            weather_embed = await self.fetch_weather_embed(user_id)
            await ctx.send(embed=weather_embed)
        except ValueError as e:
            await ctx.send(str(e))
        except Exception:
            await ctx.send("Failed to fetch weather data. Please try again later.")

    async def _weather_details(self, user_id: int) -> tuple[str, str, str]:
        prefs = None
        try:
            prefs = await asyncio.to_thread(
                preference_store.get_preferences,
                user_id,
                news_db_path=self.db_path,
            )
        except Exception as exc:
            logger.warning(
                "news.preferences_read_failed error=%s", type(exc).__name__
            )
        location = prefs.location if prefs else None
        country = prefs.country if prefs else None
        if not location or not country:
            result = self.db.execute(
                "SELECT location, country FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if result and result[0]:
                location = location or result[0]
                country = country or result[1]
        if not location:
            raise ValueError(
                "You need to set your location first using the `update_location` command."
            )
        units = (
            prefs.units
            if prefs and prefs.units in preference_store.VALID_UNITS
            else "metric"
        )
        return location, country or "", units

    async def fetch_weather_embed(self, user_id: int) -> discord.Embed:
        """Fetch weather data and return a Discord embed."""
        location, country, units = await self._weather_details(user_id)
        place = f"{location} {country}".strip() if country else location
        # quote_plus encodes the space between location and country and
        # neutralizes any leftovers; explicit timeout instead of aiohttp's
        # 300s default.
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30)
        ) as session:
            async with session.get(
                f"https://wttr.in/{quote_plus(place)}?format=j1"
            ) as response:
                if response.status != 200:
                    raise Exception("Failed to fetch weather data.")

                weather_data = await response.json()
                return build_weather_embed(weather_data, units)

    def _topic_choices(self, interaction, limit=100):
        user_id = interaction_user_id(interaction)
        if not user_id:
            return []
        try:
            rows = self.db.execute(
                "SELECT topic, source FROM preferences WHERE user_id = ? "
                "ORDER BY rowid LIMIT ?",
                (user_id, max(1, min(int(limit), 100))),
            ).fetchall()
        except Exception:
            return []
        choices = []
        for index, (topic, source) in enumerate(rows, start=1):
            label = f"{index}. {topic}"
            if source:
                label += f" ({source})"
            choices.append((label, str(topic)))
        return choices

    @remove_task_command.autocomplete("task_id")
    async def news_task_id_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction,
            filter_int_choices(self._task_id_choices(interaction), current),
        )

    @remove_topic.autocomplete("topic")
    async def remove_topic_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction, filter_choices(self._topic_choices(interaction), current)
        )

    @clear_topics.autocomplete("confirmation")
    async def clear_topics_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction, filter_choices([("confirm", "confirm")], current)
        )


async def setup(bot):
    await bot.add_cog(NewsAgent(bot))
    logger.info("NewsAgent cog loaded.")
