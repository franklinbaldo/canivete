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
    When I end the active run
    Then the command exits with code 1
    And the output contains "check(s) failed"

  Scenario: End closes the run when checks pass
    Given a run of "demo" has been started
    And the file ".done" exists in the workspace
    When I end the active run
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
