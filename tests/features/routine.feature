Feature: Workspace-defined routines as state machines
  As an AI agent
  I want to advance through a routine defined in my own workspace
  So that scheduled prompts can stay minimal while the procedure stays fresh

  Background:
    Given the routine workspace is empty
    And a routine "demo" exists with steps "Look,Touch,Wrap" and check "test -f .done"

  Scenario: Listing available routines
    When I run canivete with arguments "routine list"
    Then the command exits with code 0
    And the output contains "demo"

  Scenario: Init prints the first step and a run id
    When I run canivete with arguments "routine init demo"
    Then the command exits with code 0
    And the output contains "step 1/3"
    And the output contains "Look"

  Scenario: Next advances to the second step
    Given a run of "demo" has been started
    When I advance the active run
    Then the command exits with code 0
    And the output contains "step 2/3"
    And the output contains "Touch"

  Scenario: End refuses when checks fail
    Given a run of "demo" has been started
    When I advance the active run
    And I advance the active run
    And I end the active run
    Then the command exits with code 1
    And the output contains "check(s) failed"

  Scenario: End closes the run when checks pass
    Given a run of "demo" has been started
    And the file ".done" exists in the workspace
    When I advance the active run
    And I advance the active run
    And I end the active run
    Then the command exits with code 0
    And the output contains "closed"

  Scenario: End refuses before the final step without --force
    Given a run of "demo" has been started
    When I end the active run
    Then the command exits with code 1
    And the output contains "Refusing to end"

  Scenario: End with --force closes early
    Given a run of "demo" has been started
    And the file ".done" exists in the workspace
    When I run canivete with arguments "routine end --run ACTIVE --force"
    Then the command exits with code 0
    And the output contains "closed"

  Scenario: Status with no active run reports empty
    When I run canivete with arguments "routine status"
    Then the command exits with code 0
    And the output contains "no active runs"

  Scenario: Multiple active runs require --run
    Given a run of "demo" has been started
    And a run of "demo" has been started
    When I run canivete with arguments "routine next"
    Then the command exits with code 1
    And the output contains "Multiple active runs"

  Scenario: Goto jumps to a step
    Given a run of "demo" has been started
    When I goto step 3 in the active run
    Then the command exits with code 0
    And the output contains "step 3/3"

  Scenario: Init refuses path-traversal in the routine name
    When I run canivete with arguments "routine init ../etc/passwd"
    Then the command exits with code 1
    And the output contains "Invalid routine name"

  Scenario: Show pretty-prints a routine spec without starting a run
    When I run canivete with arguments "routine show demo"
    Then the command exits with code 0
    And the output contains "Look"
    And the output contains "End checks"
    And no run is active

  Scenario: Abort closes the active run unconditionally
    Given a run of "demo" has been started
    When I abort the active run
    Then the command exits with code 0
    And no run is active

  Scenario: Init --parent rejects an invalid run id format
    When I run canivete with arguments "routine init demo --parent garbage"
    Then the command exits with code 1
    And the output contains "Invalid --parent"

  Scenario: Init --parent rejects a parent whose current step does not call this routine
    Given a run of "demo" has been started
    When I run canivete with arguments "routine init demo --parent ACTIVE"
    Then the command exits with code 1
    And the output contains "does not call"

  Scenario: Sub-routine loop — parent auto-advances when while becomes false
    Given a parent routine "outer" loops sub-routine "inner" while ".loop-marker" is missing
    And a child routine "inner" exists with one trivial step
    And a run of "outer" has been started
    When I advance the active run
    Then the output contains "Loop step"
    When I init sub-routine "inner" under the parent
    And I end the sub-routine
    Then the output contains "Loop again"
    When I init sub-routine "inner" under the parent
    And the file ".loop-marker" exists in the workspace
    And I end the sub-routine
    Then the output contains "Auto-advanced parent"

  Scenario: Next refuses to advance past a loop step whose while is still true
    Given a parent routine "outer" loops sub-routine "inner" while ".loop-marker" is missing
    And a child routine "inner" exists with one trivial step
    And a run of "outer" has been started
    When I advance the active run
    And I advance the active run
    Then the command exits with code 1
    And the output contains "while: is still true"

  Scenario: Current re-prints the active step body without advancing
    Given a run of "demo" has been started
    When I advance the active run
    And I run canivete with arguments "routine current"
    Then the command exits with code 0
    And the output contains "step 2/3"
    And the output contains "Touch"

  Scenario: Spec parser rejects missing frontmatter
    Given a malformed routine "broken" with no frontmatter exists
    When I run canivete with arguments "routine show broken"
    Then the command exits with a non-zero code
    And the output contains "missing YAML frontmatter"
