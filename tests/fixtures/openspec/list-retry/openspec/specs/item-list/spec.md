# Item list

## Purpose

Display items loaded from the list service and give users clear feedback when no items are available.

## Requirements

### Requirement: List display

The application SHALL display the items returned by the list service.

#### Scenario: Show a populated list
- **WHEN** the service returns one or more items
- **THEN** the application displays the items in the order returned
