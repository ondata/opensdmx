# opensdmx

The vocabulary of opensdmx: a command-line client that discovers and retrieves statistical data from SDMX providers.

## Dataflows and their data

**Dataflow**:
A dataset published by a **Provider** and identified by an id, whose observations are normally retrieved through the SDMX data endpoint.
_Avoid_: table, cube

**Parent dataflow**:
The **Dataflow** another one derives from, read from its id where the **Provider** declares how (ISTAT: `{parent}_DF_{dsd}_{n}`). Its title tells apart dataflows with the same title and category.
_Avoid_: container, root dataflow

**File-only dataflow**:
A **Dataflow** that its **Provider** declares as having no data behind the SDMX data endpoint; its data are published only as **Attached files**. Having an **Attached file** does not by itself make a dataflow file-only.
_Avoid_: bulk dataflow, ONLY_FILE dataflow

**Attached file**:
A link a **Provider** attaches to a **Dataflow**, given as a URL with a short label: usually a downloadable data file (e.g. a zip of spreadsheets), sometimes a document or a portal page.
_Avoid_: bulk file, bulk download

**Provider**:
An organisation exposing an SDMX REST endpoint (ISTAT, Eurostat, OECD, …), with its own quirks declared per provider.
_Avoid_: portal, source
