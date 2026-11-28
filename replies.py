"""Interactive randomized reply pools across all bot modules (formatted with T() bold-italic)."""
from __future__ import annotations

import random

from common import T

me_admin_required = [
    "Oops! Looks like I need admin powers to do that!",
    "Sorry, I can't do that without admin privileges.",
    "Give me admin or give me nothing!",
    "I'm not powerful enough to perform this action... yet.",
    "Admin rights not found! Please grant me admin to continue.",
    "This action requires admin privileges. Try giving me a little power?",
    "I'd love to help, but I need admin rights for this!",
    "Permission denied! I need admin powers to proceed.",
    "No admin rights, no party.",
    "Help me help you — grant me admin privileges.",
    "This command requires admin rights. Please check my permissions.",
    "I don't have the necessary permissions to complete this request.",
    "Admin access is required for this feature to work.",
    "Ensure that I have admin privileges before using this command.",
]

promote_already_admin_reply = [
    "They already have all the power they need.",
    "No need to promote twice, unless you want to break the matrix.",
    "This user is already basking in admin glory.",
    "Admin status confirmed. Over-promoting might cause an ego boost.",
    "Relax, they are already in the admin club.",
    "Promoting someone who's already an admin is like adding water to the ocean.",
    "They already wear the admin crown.",
    "Double admin? That's not a thing.",
    "This user is already part of the elite team.",
    "Mission aborted. User is already an admin.",
]

user_owner_reply = [
    "Nice try, but you can't mess with the boss.",
    "That's the owner. You wouldn't want to anger them.",
    "This is not a democracy. The owner stays in power.",
    "You can't touch the one who created this kingdom.",
    "Sorry, but the owner's position is untouchable.",
    "Taking action on the owner? That's above my pay grade.",
    "The owner has immunity from mortal commands.",
    "This action cannot be performed on the chat owner.",
    "The chat owner has ultimate control. Action skipped.",
]

demote_already_not_admin_reply = [
    "They can't be demoted further. They're already at rock bottom.",
    "You can't remove power from someone who has none.",
    "Demotion failed. The user is already a regular mortal.",
    "No need to kick them off the throne; they weren't sitting on it.",
    "Mission aborted. They're already part of the common folk.",
    "They're as non-admin as it gets.",
    "Relax, they don't have any power to begin with.",
    "You're trying to fire someone who wasn't hired.",
    "No admin badge detected. No action needed.",
    "They're already in the powerless club.",
]

user_already_ban = [
    "Access denied! The user is already banned.",
    "Oops! This user has already been banned.",
    "This user is no longer allowed here.",
    "Notice: User is already on the banned list.",
    "This user cannot be re-banned; they're already out.",
    "Action blocked: User has an active ban.",
]

user_not_banned = [
    "User is in good standing, no ban found.",
    "This user is not currently banned.",
    "All clear! The user is not banned.",
    "No restrictions found for this user.",
    "Confirmed: User is not on the banned list.",
    "Good news! This user is not banned.",
]

user_already_muted = [
    "This user is already muted.",
    "Mute status confirmed: User is already muted.",
    "No action needed; the user is already muted.",
    "This user can't speak; they're already muted.",
    "Alert: User is currently under mute.",
]

user_not_muted = [
    "This user is not muted.",
    "User has full speaking privileges.",
    "No mute found for this user.",
    "Confirmed: User is not under mute.",
    "User is free to speak, no mute applied.",
]

user_is_admin = [
    "This action can't be performed because the user is an admin.",
    "Error: Action not allowed for admin users.",
    "Action blocked: The user has admin privileges.",
    "Admins are exempt from this action.",
    "Cannot execute this action on an admin user.",
    "Nice try, but admins have plot armor here.",
]

user_not_admin = [
    "You lack the administrator privileges to perform this action.",
    "Error: This command requires admin status.",
    "This operation is restricted to admins only.",
    "Nice try, mortal — only admins can run this command.",
    "Your current role doesn't allow you to perform this task.",
    "Please ask a group admin to run this for you.",
]

# Additional interactive pools for every module
no_target_reply = [
    "Who am I supposed to target? Reply to a message or pass an ID / @username.",
    "Target missing! Reply to someone or provide their @username / user ID.",
    "I can't read minds yet — reply to a user or give me their ID / @username.",
    "Point me at a user first (reply, user ID, or @username).",
]

group_only_reply = [
    "This command only works inside groups — bring me to a chat!",
    "Nothing to defend in DMs! Try using this inside a group.",
    "Group-only command! Add me to a group and run it there.",
]

ban_success_quip = [
    "Hammer dropped! Out they go.",
    "One less troublemaker in the group.",
    "Exiled from this realm permanently.",
    "Goodbye and don't forget to close the door on the way out.",
]

mute_success_quip = [
    "Silence is golden — tape applied.",
    "Microphone unplugged for now.",
    "Shhh... time for a quiet timeout.",
    "Chat privileges revoked.",
]

kick_success_quip = [
    "Shown the exit politely (sort of).",
    "Booted out of the chat!",
    "Take a breather outside.",
]

warn_quip = [
    "Careful now — strikes add up fast!",
    "Consider this your friendly reminder to follow the rules.",
    "Watch your step, another strike is waiting.",
    "Rule check! Let's keep the chat clean.",
]

antiflood_quip = [
    "Slow down, speedster! Flooding isn't allowed here.",
    "Whoa there — take a breath between messages!",
    "Spam radar triggered! Flood control stepped in.",
]

wordfilter_quip = [
    "Watch your language! Unauthorized text was swept away.",
    "Keep the chat clean — that message broke group rules.",
    "Language filter activated — message removed.",
]

guardian_edit_quip = [
    "Sneaky edit spotted and cleaned up!",
    "Edited message vanished by Guardian.",
    "No sneaky edits allowed here!",
]

nightmode_quip = [
    "Shhh... it's night mode! Stickers and GIFs sleep until 7 AM IST.",
    "Night owl alert! Stickers & GIFs are locked until morning.",
]

couple_not_enough_reply = [
    "Not enough active humans in this chat to play matchmaker yet!",
    "Need at least 2 active members to form a couple of the day.",
    "Chat's too quiet — let more members talk so I can pick a couple!",
]

tagall_done_reply = [
    "Everyone has been pinged!",
    "Roll call complete!",
    "Mentioning finished — wake up everyone!",
]

bot_self_reply = [
    "Hey, don't try that on me! I'm the one guarding this place.",
    "Nice try, but I have immunity against my own commands.",
    "Targeting the defender bot? Bold move, declined.",
]

POOLS: dict[str, list[str]] = {
    "me_admin_required": me_admin_required,
    "promote_already_admin": promote_already_admin_reply,
    "user_owner": user_owner_reply,
    "demote_already_not_admin": demote_already_not_admin_reply,
    "user_already_ban": user_already_ban,
    "user_not_banned": user_not_banned,
    "user_already_muted": user_already_muted,
    "user_not_muted": user_not_muted,
    "user_is_admin": user_is_admin,
    "user_not_admin": user_not_admin,
    "no_target": no_target_reply,
    "group_only": group_only_reply,
    "ban_success": ban_success_quip,
    "mute_success": mute_success_quip,
    "kick_success": kick_success_quip,
    "warn": warn_quip,
    "antiflood": antiflood_quip,
    "wordfilter": wordfilter_quip,
    "guardian_edit": guardian_edit_quip,
    "nightmode": nightmode_quip,
    "couple_not_enough": couple_not_enough_reply,
    "tagall_done": tagall_done_reply,
    "bot_self": bot_self_reply,
}


def pick(category: str, *, fancy: bool = True) -> str:
    """Return a fresh random interactive reply for the given category."""
    pool = POOLS.get(category) or ["Action completed."]
    chosen = random.choice(pool)
    return T(chosen) if fancy else chosen
