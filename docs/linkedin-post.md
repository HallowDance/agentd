agentd is a small daemon I wrote that runs Claude Code on GitHub issues. I write an issue, move its card to Ready on a GitHub Projects board, and agentd has the agent work on it in its own git worktree and open a pull request. If the agent's unsure about something it asks on the issue and carries on once I've replied. When I run out of Claude usage, Codex takes over.

Most of my time with it goes into writing the issues. I get fewer questions if I take the time to explain the problem properly and write down how to check that it works. After that it's mostly reading diffs. The agents still misread an issue every now and then, so I read every one before merging.

The review happens on the PR. I get a Telegram message whenever a card changes status, so if I'm away from the computer I can open the PR on my phone, leave a few comments and write AGENT GO, and there's a new commit by the time I'm back.

It's a single Python file and MIT-licensed: https://github.com/HallowDance/agentd

I've written about how it works in more detail at https://theorycorner.com/agentd.html and https://theorycorner.com/agentd-update.html
