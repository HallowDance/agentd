I've got more ideas for my side projects than evenings to work on them.
I'd still spend a good part of those evenings sat at a terminal waiting for Claude Code to finish.

It occurred to me I might as well put what I wanted done in a GitHub issue and go and do something else.

So I wrote agentd, a small daemon that watches a GitHub Projects board. Once I move a card to Ready, agentd runs Claude Code on the issue and opens a pull request. If the agent's unsure about something it asks me on the issue and carries on once I've replied. If I run out of Claude usage, Codex takes over.

I get a Telegram message whenever a card changes status - if it's in review I can open the PR on my phone and leave a few comments. I write AGENT GO when I'm done and by the time I'm back there's a new commit.

What takes me the longest these days is deciding what exactly I want done and explaining it in the issue - the agents do the actual typing. They do still misread things every now and then, so I read every diff before merging.

It's a single Python file and MIT-licensed:
https://github.com/HallowDance/agentd

More on my blog:
https://theorycorner.com/agentd.html
https://theorycorner.com/agentd-update.html
