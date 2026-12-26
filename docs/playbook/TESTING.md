# Testing when assistants write the code and the tests

An assistant writes a test in a minute. The danger is not too few tests, it is green ones that prove nothing. The figures are one
team's, September to December 2026.

## 1. Red first

Write the test, run it on the old code, see it fail **for the reason you expected**, then change the code. The report names both
runs. A test that was never red may test nothing: we had a test file without the line that starts it. It printed nothing, ended
with 0, and counted as passed.

## 2. One planted fault for each rule

Take one rule out of the code in a private copy and run the tests. If they stay green, the test is worthless, whatever it is
called.

- Over 22 modules we planted 411 faults; 231 of them lived. All those modules had green tests.
- Check that the fault landed. 18 "survivors" of one run had never been planted, because the text to replace had moved. A
  replacement must match exactly once, or the run fails. In one count 49 of 529 fault scripts pointed at text that was gone.
- Start with a control: the copy without a fault must be green.
- Examples to copy: `tools/tests/order_mutants.py`, `tools/tests/guardian_first_four_mutants.py`.

## 3. The third repair of one kind is a law

When the same kind of fault comes back, stop repairing single places. Write one test that walks ALL places (every screen, every
command, every config key) and fails for each that breaks the rule. It also catches the place nobody has written yet.

## 4. A skipped check is not a green one

- In one suite 25 of 77 checks could disappear without anybody noticing. Print how many ran, and fail when there are fewer than
  last time.
- Ten checks "passed" on a browser extension that had never loaded. Test first that the thing under test is there.
- A nightly backup was green and had copied nothing: the copy program skipped the folder and ended with 0. Count what arrived.
- **"Not tested" is always said**, in the report and in `worker_done`, one line for each thing.

## 5. A red test: whose is it?

- Before anybody writes "not mine" or "red before me": the same test on the base, in a clean copy, on the same day. "Red on the
  base too" was wrong or out of date ten times in our notes.
- Then ask what is wrong, the code or the test. Of 31 red files in one night 22 were old tests that a wanted change had outdated;
  one was a real fault. Of 47 in another 33 were real, and 12 only ran out of time on a full machine.
- A test that is red only under load gets more time or fewer neighbours, not a second try until it is green.
- Do not pin a test to data that changes every day. It is red the same evening and teaches everybody to ignore red.

## 6. A fixture, not live data

Tests own their files, their folder and their home directory. Ours once ran the real clean-up on real folders, because a
default path pointed there. So a tool that deletes takes its root as an argument, and its test passes a temporary one. Never
let a `GIT_*` variable reach a test: Git would then work on the repository it names (`tools/tests/_gitenv.py`).

## 7. Few files at a time

While you work: the test of the file you changed. Before a join: the tests that use it. Before a release: everything, once.
The whole suite of every Worker at once slows all of them down and turns slow tests red. Heavy runs stand in one line:
`python tools/worker.py heavy --detach --log <file> -- <command>`.

## 8. Look at it

A layout test can pass while the picture is wrong. Open each changed screen at phone size and at computer size, with the longest
text, with nothing in it, with the keyboard open, in the light and the dark theme, and look at the picture. We sorted
520 faults that the owner had met. The largest group, 94, was "it does not stand straight". Next came "I pressed it and nothing
happened", 58, and "what I had there is missing here", 55. Walk the product the way a
person uses it: press twice, go back, close by every way out.

## 9. A second reader

A model does not see its own blind spot. On the same 788 items one family raised 120 objections and another 26, and only 12 were the
same. Use another family for review; a fresh session of the same one is the minimum (`python tools/commit_review.py status`).
Check what the reader says too: the largest group of false alarms from our model testers, 38 %, was a wish sold as a fault.

## 10. What a green test does not prove

- that the code runs where the user is: the released build may be older than the branch;
- that somebody can find the button; that the text is true; that it is quick enough on a weak phone;
- anything about the case nobody thought of.

## 11. Before a release, and the way back

1. Name the release by its commit, and build from a clean copy of exactly that commit. A build from the work tree once brought
   unfinished work to the owner's phone.
2. The whole suite on that commit. Walk the main path of a user on the built thing, not on the development server.
3. Write down what is live now and the command that brings it back. Try the command before you need it.
4. Release, then ask the live thing for its own mark, and compare it with the commit. A walk counts only for the build it was
   made on; if the build changed in between, walk again.
5. Something is wrong: go back first, look for the cause after. Data that only the new version can read is the one thing that
   blocks the way back, so change the format one release before you need it.
