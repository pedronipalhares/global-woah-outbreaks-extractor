import pandas as pd
import numpy as np
import requests as rq
import ssl
import sys
import urllib3
import warnings
import logging
from datetime import datetime
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib3.util.ssl_ import create_urllib3_context
from import_utils import save_dataset, ensure_datasets_dir

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Offline compatibility.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from offline_io import track_run, record_series  # noqa: E402
OFFLINE_ENABLED = True

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
warnings.simplefilter(action='ignore', category=FutureWarning)
warnings.filterwarnings("ignore")


class TLSAdapter(rq.adapters.HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        ctx = create_urllib3_context()
        ctx.check_hostname=True
        ctx.verify_mode = ssl.CERT_REQUIRED
        kwargs['ssl_context'] = ctx
        return super().init_poolmanager(*args, **kwargs)


class GlobalWOAHOutbreaksExtractor:
    def __init__(self):
        self.base_url = 'https://wahis.woah.org/api/v1/pi'
        self.filename = 'GLOBAL_WOAH_Outbreaks'
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": "https://wahis.woah.org",
            "Referer": "https://wahis.woah.org/",
        }

        self.session = rq.session()
        self.session.mount('https://', TLSAdapter())

        # Target diseases -> WOAH first-level disease IDs
        self.diseases = {
            'Foot-and-Mouth Disease (FMD)': [437],
            'African Swine Fever (ASF)': [55],
            'Classical Swine Fever (CSF)': [102],
            'Bovine Spongiform Encephalopathy (BSE)': [89],
            'Newcastle Disease': [786],
            'Lumpy Skin Disease (LSD)': [769],
            'Peste des Petits Ruminants (PPR)': [805],
            'Highly Pathogenic Avian Influenza (HPAI) - poultry': [668],
            'Highly Pathogenic Avian Influenza (HPAI) - non-poultry/wild': [671],
            'Highly Pathogenic Avian Influenza (HPAI) - bovines': [922],
            'Low Pathogenic Avian Influenza (LPAI, notifiable)': [888],
        }

    def _post(self, path: str, payload: dict, timeout: int = 120) -> rq.Response:
        url = f"{self.base_url}{path}?language=en"
        r = self.session.post(url, json=payload, headers=self.headers, verify=True, timeout=timeout)
        r.raise_for_status()
        return r

    def _fetch_outbreaks_for_disease(self, disease_label: str, disease_ids: list) -> pd.DataFrame:
        logger.info(f"Fetching outbreaks for {disease_label} (ids={disease_ids})")
        payload = {"firstDiseases": disease_ids}
        r = self._post('/map-data/outbreaks-from-event-filter', payload, timeout=300)
        data = r.json() or []
        df = pd.DataFrame(data)
        df['disease_group'] = disease_label
        logger.info(f"  -> {len(df):,} outbreaks")
        return df

    def _fetch_events_for_disease(self, disease_ids: list) -> pd.DataFrame:
        all_rows = []
        page_size = 500
        page = 0
        while True:
            payload = {
                "firstDiseases": disease_ids,
                "pageNumber": page,
                "pageSize": page_size,
                "reportTypes": [],
                "eventStatuses": [],
                "countries": [],
            }
            r = self._post('/event/filtered-list', payload, timeout=120)
            body = r.json()
            rows = body.get('list', []) or []
            if not rows:
                break
            all_rows.extend(rows)
            total = body.get('totalSize', 0)
            if (page + 1) * page_size >= total:
                break
            page += 1
        df = pd.DataFrame(all_rows)
        return df

    def _fetch_all(self) -> tuple:
        outbreaks_frames = []
        events_frames = []

        with ThreadPoolExecutor(max_workers=6) as ex:
            ob_futs = {ex.submit(self._fetch_outbreaks_for_disease, lab, ids): lab
                       for lab, ids in self.diseases.items()}
            ev_futs = {ex.submit(self._fetch_events_for_disease, ids): lab
                       for lab, ids in self.diseases.items()}

            for f in as_completed(ob_futs):
                outbreaks_frames.append(f.result())
            for f in as_completed(ev_futs):
                df = f.result()
                df['disease_group'] = ev_futs[f]
                events_frames.append(df)

        outbreaks = pd.concat(outbreaks_frames, ignore_index=True)
        events = pd.concat(events_frames, ignore_index=True)
        return outbreaks, events

    def _process(self, outbreaks: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
        # Reports -> unique event metadata (keep latest report per event)
        events = events.sort_values('submissionDate').drop_duplicates('eventId', keep='last')
        event_meta = events[['eventId', 'country', 'disease', 'subType',
                             'eventStatus', 'submissionDate', 'isAquatic']].copy()
        event_meta.columns = ['eventId', 'country', 'disease_full_name', 'serotype_or_strain',
                              'outbreak_status', 'last_updated', 'is_aquatic']

        df = outbreaks.merge(event_meta, on='eventId', how='left')

        # Build the long-format output
        out = pd.DataFrame({
            'event_id': df['eventId'],
            'outbreak_id': df['outbreakId'],
            'report_date': pd.to_datetime(df['last_updated'], errors='coerce').dt.date,
            'start_date': pd.to_datetime(df['startDate'], errors='coerce').dt.date,
            'end_date_if_resolved': pd.to_datetime(df['endDate'], errors='coerce').dt.date,
            'country': df['country'],
            'admin1_region': df['locationName'],
            'disease_group': df['disease_group'],
            'disease': df['disease_full_name'],
            'serotype_or_strain': df['serotype_or_strain'],
            'species': np.nan,
            'outbreak_status': df['outbreak_status'],
            'cases': df['totalCases'],
            'deaths': np.nan,
            'destroyed': np.nan,
            'slaughtered': np.nan,
            'susceptible': np.nan,
            'source_type_wild_or_domestic': df['animalCategory'],
            'latitude': df['latitude'],
            'longitude': df['longitude'],
            'last_updated': pd.to_datetime(df['last_updated'], errors='coerce'),
        })

        out = out.sort_values(['start_date', 'event_id', 'outbreak_id'], na_position='last')
        out = out.reset_index(drop=True)
        return out

    def _save(self, df: pd.DataFrame) -> None:
        output_dir = ensure_datasets_dir()
        output_path = output_dir / f"{self.filename}.csv"
        save_dataset(df, output_path, index=False)
        logger.info(f"Saved {len(df):,} rows -> {output_path}")

    def extract(self) -> pd.DataFrame:
        logger.info("Starting WOAH WAHIS outbreaks extraction")
        outbreaks, events = self._fetch_all()
        logger.info(f"Raw totals: outbreaks={len(outbreaks):,}, event-reports={len(events):,}")
        df = self._process(outbreaks, events)
        self._save(df)
        logger.info(f"Date range: {df['start_date'].min()} -> {df['start_date'].max()}")
        logger.info(f"Diseases covered: {df['disease_group'].nunique()}")
        return df


def run():
    with track_run("global_woah_outbreaks") as stats:
        extractor = GlobalWOAHOutbreaksExtractor()
        df = extractor.extract()

        # Compatibility conversion: registry-style series keyed on start_date per outbreak.
        # value = cases; identifying info (event_id, outbreak_id, country,
        # disease_group, etc.) goes into dims. (series_id, date, dims) must
        # be unique so we include outbreak_id+event_id to disambiguate.
        dim_cols = [
            "event_id", "outbreak_id", "country", "admin1_region",
            "disease_group", "disease", "serotype_or_strain",
            "outbreak_status", "source_type_wild_or_domestic",
        ]
        available_dims = [c for c in dim_cols if c in df.columns]
        long = pd.DataFrame({
            "date": pd.to_datetime(df["start_date"], errors="coerce").dt.date,
            "value": pd.to_numeric(df.get("cases"), errors="coerce").fillna(0).astype(float),
        })

        def _mk_dims(row):
            out = {}
            for k in available_dims:
                v = row[k]
                if v is None or (isinstance(v, float) and pd.isna(v)):
                    continue
                out[k] = str(v)
            return out

        long["dims"] = df[available_dims].apply(_mk_dims, axis=1)
        long = long.dropna(subset=["date"])
        result = record_series(
            long, series_id="GLOBAL_WOAH_OUTBREAKS",
            run_id=stats["run_id"],
        )
        stats["rows_written"] += result.rows_written
        stats["rows_added"]   += result.rows_added
        stats["rows_revised"] += result.rows_revised
        logger.info(
            f"Compatibility hook: processed {result.rows_written}, added {result.rows_added}, "
            f"revised {result.rows_revised}"
        )
        return df


if __name__ == "__main__":
    run()
