# Retry an empty item list

## Why

Users need to retry loading the item list when the first request returns no items.

## What Changes

- Show a retry action on the empty list and fetch the current items when it is selected.
- Preserve the existing display of a populated list.

## Impact

- Affected specs: item-list
- Affected code: item list loading and rendering
