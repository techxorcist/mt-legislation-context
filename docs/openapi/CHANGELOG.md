# Changes observed in the legmt API documents and reference tables

Newest first. Entries are written by `pipeline.jobs.spec_watch`.

## 2027-01-01: bills, committees

### `bills` service
- info.version: `0.291.1` -> `0.291.2`
- Descriptions changed on 1 property: `Vote.billStatus`

### `committees` service
- info.version: `0.284.2` -> `0.284.4`
- Properties added: `NonStandingCommitteeMeetingMinutesEvent.propylonUuid`, `StandingCommitteeMeetingMinutesEvent.propylonUuid`
- Newly required: `NonStandingCommitteeMeetingMinutesEvent.propylonUuid`, `StandingCommitteeMeetingMinutesEvent.propylonUuid`

## 2026-12-23: bills, committees, legislators

### `bills` service
- info.version: `0.289.1` -> `0.291.1`

### `committees` service
- info.version: `0.284.0` -> `0.284.2`
- Properties removed: `NonStandingCommitteeMeetingMinutes.events`, `StandingCommitteeMeetingMinutes.events`

### `legislators` service
- info.version: `0.184.1` -> `0.185.0`
- Enum `LegacyLegislator.position`: added `MINORITY_CAUCUS_CHAIR`
- Enum `LegislativeTerm.position`: added `MINORITY_CAUCUS_CHAIR`

## 2026-12-16: bills, committees, legislators, docs

### `bills` service
- info.version: `0.289.0` -> `0.289.1`

### `committees` service
- info.version: `0.282.1` -> `0.284.0`

### `legislators` service
- info.version: `0.183.0` -> `0.184.1`
- Operations added: `POST /v2/legislativeTerms/search`
- Schemas added: `LegacyLegislator`, `LegislativeTerm`, `LegislativeTermFilterCriteria`, `PageLegislativeTerm`
- Properties removed: `Legislator.chamber`, `Legislator.district`, `Legislator.electionStatus`, `Legislator.endDate`, `Legislator.legislature`, `Legislator.politicalParty`, `Legislator.position`, `Legislator.startDate`
- Descriptions changed on 1 property: `Legislator.sessionMemberships`

### `docs` service
- Operations removed: `POST /v1/documents/longPdfUrl`, `POST /v1/documents/shortPdfUrl`

## 2026-12-09: bills

### `bills` service
- info.version: `0.288.0` -> `0.289.0`

## 2026-12-02: committees

### `committees` service
- info.version: `0.280.0` -> `0.282.1`

## 2026-11-11: bills, committees, archive

### `bills` service
- info.version: `0.286.0` -> `0.288.0`

### `committees` service
- info.version: `0.278.0` -> `0.280.0`

### `archive` service
- info.version: `0.70.0` -> `0.71.0`
- Properties added: `Legislator.chamber`

## 2026-11-02: bills, committees, legislators, archive

### `bills` service
- info.version: `v1` -> `0.286.0`
- Schemas added: `ProgressCategoryEffectivePeriod`
- Properties added: `BillFilterCriteria.latestBillStatusProgressCategoryEffectivePeriod`
- Descriptions changed on 1 property: `BillStatus.scheduledBillHearingId`

### `committees` service
- info.version: `0.277.0` -> `0.278.0`
- Operations added: `DELETE /v1/staffMemberships/{id}`, `POST /v1/staffMemberships`
- No longer required: `StaffMembership.propylonUuid` _(added by hand: `spec_watch` did not diff `required` lists until #86)_

### `legislators` service
- info.version: `0.182.1` -> `0.183.0`

### `archive` service
- info.version: `0.69.0` -> `0.70.0`
- Descriptions changed on 20 properties: `BillFilterCriteria.billSortDirection`, `BillFilterCriteria.billTypes`, `BillFilterCriteria.chamber`, `BillFilterCriteria.committeeCode`, `BillFilterCriteria.currentProgressCategory`, `BillFilterCriteria.currentStatus`, `BillFilterCriteria.dateFrom`, `BillFilterCriteria.dateTo`, `BillFilterCriteria.deadlineCategories`, `BillFilterCriteria.drafter`, `BillFilterCriteria.hasAmendment`, `BillFilterCriteria.hasFiscalNote` ...

## 2026-10-14: committees, legislators, archive

### `committees` service
- info.version: `v1` -> `0.277.0`

### `legislators` service
- info.version: `v1` -> `0.182.1`
- Schemas added: `PageDistrict`, `PageExternalPerson`, `PageStaffMember`, `PageableObject`, `SortObject`

### `archive` service
- info.version: `v0` -> `0.69.0`

## 2026-10-12: baseline

First snapshot of the five service documents (`bills`, `committees`,
`legislators`, `docs`, `archive`) and the four reference tables
(`billStatusCodes`, `billProgressCategories`, `archive-actionTypes`,
`archive-progressCategories`), taken from `https://api.legmt.gov` on
2026-10-12. Nothing to diff against yet. The tables already carry the August
2026 vocabulary (status names without outcome suffixes; every
`standingCommitteeStatusGrouping.name` is `test_name`).

