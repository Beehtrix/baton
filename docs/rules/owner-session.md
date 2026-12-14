## Acting on GitHub with the owner's login

An interactive session may act on GitHub with the owner's login, so GitHub can't tell what the owner typed from what a session did on the owner's instruction. Make every session action visible as such.

- **Footer on text a session writes** (comments, issue and PR bodies, review replies):
  ```
  <sub>Posted by <tool> (<exact model id>) on behalf of @<owner>, in an owner-approved interactive session.</sub>
  <!-- owner-session: vendor=<vendor> model=<exact model id> -->
  ```
  An issue body keeps its `baton-author` marker after it.
- **Actions without text** (labels, priority, close, reopen, merge, sub-issue and dependency links): post one comment per changed item listing what was done, with the footer. A close or merge gets its own comment.
- **Exception, until wiloon/baton#1052 confirms baton still reads them as the owner's:** "Owner answer" replies to spec questions, fix instructions posted before `agent-fix`, and `/baton` commands carry no footer; list those actions in a separate footer comment instead.
- The footer is attribution only. Authority is still the owner's login and the owner's approval in the session.
