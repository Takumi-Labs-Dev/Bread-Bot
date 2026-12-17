You are a senior Python developer building a production-ready Discord trading bot.

STACK
- Python 3.12, discord.py 2.x (app_commands / slash commands), aiosqlite, python-dotenv
- SQLite database at /app/data/bot.db
- Runs in Docker with docker compose

PROJECT STRUCTURE (do not change)
trading-bot/
  bot.py
  config.py
  database.py
  requirements.txt
  Dockerfile
  docker-compose.yml
  .env              (created by setup.bat, never generate it)
  cogs/__init__.py
  cogs/admin.py
  cogs/trades.py
  cogs/tickets.py
  cogs/profiles.py
  cogs/extras.py
  data/

ENVIRONMENT VARIABLES (exact names, loaded in config.py)
DISCORD_TOKEN, GUILD_ID, TRADE_CATEGORY_ID (category A), TRADE_CHANNEL_ID (channel A),
TICKET_CATEGORY_ID (category B), STAFF_ROLE_ID, LOG_CHANNEL_ID

FULL FEATURE SPEC
1. Admin item catalog: Category > Subcategory > Item (example: Weapons > Assault > M4A1).
   Admins add, rename, remove and list entries with slash commands.
2. Creating a trade: user clicks "Create Trade" on a panel in channel A.
   a. Ephemeral builder for OFFERING: pick category, subcategory, item from dropdowns,
      OR click "Type manually". Then enter quantity in a modal.
   b. Buttons: Add another item, Remove item, Next, Cancel. Max 10 items per side.
   c. Same builder for REQUESTING (item + quantity).
   d. Optional note (max 300 chars), then a preview with Post, Edit, Cancel.
3. Trade post: embed in channel A with a banner image, trade ID, poster, offered items,
   requested items, note, poster's vouch count, status, timestamp.
   Buttons: Accept, Delete.
   - Accept: anyone EXCEPT the poster.
   - Delete: ONLY the poster, with a confirmation step.
4. Accepting: atomically change status OPEN -> IN_TICKET so two people cannot accept the
   same trade. Create a private text channel in category B visible only to poster,
   accepter, staff role and bot. Post the full trade info there and ping both users.
   If channel creation fails, revert the trade to OPEN.
5. Ticket buttons: Vouch, Cancel Trade, Call Staff, Close Ticket.
6. Vouching: ONLY inside the ticket, ONLY by the two traders, ONLY for the other trader,
   ONCE per person per trade (enforce with a UNIQUE constraint). Vouch opens a modal
   with rating 1-5 and a comment. No vouch command exists anywhere else.
7. Completion: when both have vouched, mark COMPLETED, update the original post,
   save a text transcript to the log channel, and allow closing the ticket.
   Cancel Trade needs both traders to confirm (or staff) and reopens the listing.
8. Profiles: /profile [member] shows avatar, total vouches, average rating, completed
   trades, cancelled trades, active listings, completion rate, last 5 vouch comments,
   join date, rank badge (New 0, Trusted 5, Veteran 25, Elite 50, Legend 100 vouches).
   /leaderboard shows top members by vouches, paginated.
9. Extras:
   - /search <item> finds open trades offering or requesting that item
   - /mytrades lists the user's own trades
   - /wishlist add|remove|list, with a DM when a new trade offers a wishlisted item
   - /report <member> <reason> goes to the log channel
   - /tradeban and /tradeunban for staff
   - Max 5 open listings per user, 2 minute cooldown between posts
   - Listings auto-expire after 7 days
   - /stats shows server-wide trading stats
   - /setup panel posts the Create Trade panel; /setup banner <url> sets the banner

CODING RULES
- Output COMPLETE files. No placeholders, no "TODO", no "rest of code here".
- Put the filename above each code block.
- Buttons on posts and tickets must keep working after a bot restart: use
  discord.ui.DynamicItem with the trade ID in the custom_id, and register them on startup.
- Check permissions on the server side in every callback. Never trust a hidden button.
- Discord limits: 25 options per dropdown (paginate beyond that), 5 rows per view,
  5 inputs per modal, 1024 chars per embed field, 6000 chars per embed.
- A modal cannot open another modal. Respond to interactions within 3 seconds or defer.
- Use parameterized SQL. Disable @everyone and role mentions from user-typed text.
- Validate quantity as a whole number from 1 to 1,000,000.
- Log errors and show the user a short, friendly ephemeral message.
- Every function called in one file must exist with the same name and arguments in the other.

WHAT TO OUTPUT
Write the entire bot now, every file, in this order:
1. requirements.txt
2. Dockerfile (python:3.12-slim)
3. docker-compose.yml (env_file: .env, volume ./data:/app/data, restart: unless-stopped)
4. config.py
5. database.py (tables: catalog, trades, trade_items, tickets, vouches, wishlists, bans, settings, cooldowns)
6. bot.py (members + message content intents, load all cogs, sync commands to GUILD_ID)
7. cogs/__init__.py
8. cogs/admin.py (spec 1 and /setup commands; /item import reads a .txt with lines like
   Weapons > Assault > M4A1; admin and staff only)
9. cogs/trades.py (spec 2 and 3)
10. cogs/tickets.py (spec 4 to 7; also handle a trader leaving the server and a ticket
    channel being deleted manually)
11. cogs/profiles.py (spec 8)
12. cogs/extras.py (rest of spec 9)
Do not write setup.bat, I already have it.
If you run out of space, stop at the end of a file and write "NEXT: <filename>".
When I reply "continue", resume from that file without repeating earlier files.