## 2026-12-24 - Refuse pushes to an expanded destination
<!-- devlog-id: 2026-12-24-expanded-push-destination -->

### Result

- From a checkout that may be on the default branch, the delivery hook refuses
  a push whose refspec destination contains a shell expansion.

### Why / context

- The hook compared the unexpanded text with the default branch name, so
  `HEAD:$BRANCH` always looked like another branch.
- Partly literal destinations are refused as well. Real pushes showed that
  `feat/$NAME` can split into a second refspec, and that Git reads
  `refs/tags/$TAG` with `TAG=v1:main` as a push to main.

### Evidence

- The new hook test failed on 12 expanded destinations before the change and
  passed afterward.

### Links

- <https://github.com/sympoies/agent-runtime-kit/issues/433>
