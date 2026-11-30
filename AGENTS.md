# Agent Guidelines for the project

## General guidelines for the agent

- Stay inside the project directory. Do not take actions outside the project directory.
- Don't make git commits unless specifically asked.
- Ensure all tests pass before declaring a task completed.
- Maintain full test coverage for new code.
- Consider the requirements of the project and the architectural guidelines before making major changes.
- When the guidelines and existing project don't clearly show an architectural direction or preference for library, ask the user.
- Open design or architecture questions that the user needs to answer should be written to /agent-docs/QUESTIONS.md.  As those questions are answered, and the answers reflected in the design and implementation files, they should be removed fron the QUESTIONS.md doc.

## lmae app guidance

- When working on apps, follow the rules in app-memory-and-rerunnability.md to ensure
  memory use does not grow unbounded over continuous app runtime or cycling between
  running apps in a sequence.
- Before planning implementation for an app, study the framework components in the `lmae` python module
  and strongly prefer to use those components rather than writing display and animation code
  from scratch.
- If in the course of implementation, you find that the `lmae` framework itself needs changes,
  you must discuss those changes with the user and get approval for them before
  making changes.  This is because all the other apps rely on the framework as-is, and not all 
  of the apps are in this repository, so changes to the framework must be managed. 
- If you wish to propose new reusable components to be added to the `lmae` framework,
  discuss these plans with the user and get review and approval before proceeding
  with implementation.