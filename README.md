# ChannelForge (Discord Bot)

ChannelForge is a Discord bot that allows users with a specific role to create and manage private **text + voice** group channels inside a configured category.

Each group includes an auto-created webhook, optional group roles, admin logging, inactivity cleanup, and a 24-hour creation cooldown.

---

## Features
- Role-gated group creation
- Private text and voice channels
- Optional per-group role management
- Auto-created group webhook (with rotation support)
- Group ownership transfer
- Lock / unlock group access
- Admin logging
- Automatic cleanup of inactive or empty groups
- 24-hour cooldown on group creation (per user)

---

## Requirements
- Python **3.10+**
- A Discord application + bot token
- Bot permissions:
  - Manage Channels
  - Manage Roles (only if `USE_GROUP_ROLES=true`)
  - View Channels
  - Send Messages
  - Manage Webhooks
  - Connect / Speak

> Avoid granting Administrator unless absolutely required.

---

## Installation

### 1) Clone the repository
```bash
git clone https://github.com/<your-username>/channel-forge-discord-bot.git
cd channel-forge-discord-bot

### 2) Install dependencies
pip install -r requirements.txt

### 3) Configure environment variables
cp .env.example .env

Fill in .env:

DISCORD_TOKEN=your-bot-token
GUILD_ID=your-guild-id
WHITELIST_ROLE_ID=role-id-required-to-create-groups
GROUPS_CATEGORY_ID=category-id-for-group-channels
BOT_LOG_CHANNEL_ID=admin-log-channel-id
USE_GROUP_ROLES=true


### 4) Run the bot
python bot.py


Commands

All commands are slash commands:

/group create <name>
/group delete
/group rename <name>
/group add <user>
/group remove <user>
/group lock
/group unlock
/group webhook
/group webhook_reset
/group transfer <user>

Security Notes
Never commit your .env file
Rotate your bot token if exposed
Keep bot permissions minimal
Webhooks can be rotated at any time using /group webhook_reset














