## MODIFIED Requirements

### Requirement: List display

The application SHALL display the items returned by the list service and offer a retry action when none are available.

#### Scenario: Retry from the empty list
- **WHEN** the service returns no items and the user selects Retry
- **THEN** the application requests the list again and displays any returned items

#### Scenario: Show a populated list
- **WHEN** the service returns one or more items
- **THEN** the application displays the items in the order returned
