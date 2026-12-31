"""Summarize supplied runner evidence without certifying scientific conclusions."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / '_shared'))
from evidence_digest import file_sha256, normalize_sha256


def build(entries):
    rows=[];sources=[]
    for entry in entries:
        environment,filename=entry.split('=',1);path=Path(filename)
        result=json.loads(path.read_text())
        sources.append({'environment':environment,'path':str(path),'sha256':file_sha256(path)})
        # The old validated flag had incompatible meanings across runners. Keep
        # historical files intact; never translate it into scientific acceptance.
        schema = result.get('schema_version')
        checks = result.get('checks_passed') if schema in ('science-result/2', 'science-result/3') else None
        if schema == 'science-result/3':
            normalize_sha256(result.get('input_sha256'))
            scripts = result.get('scripts', {})
            if scripts is not None and not isinstance(scripts, dict):
                raise ValueError('science-result/3 scripts must be an object')
            for digest in (scripts or {}).values():
                normalize_sha256(digest)
        for step in result.get('steps',[]):
            input_digest = step.get('input_sha256')
            if input_digest is not None or schema == 'science-result/3':
                input_digest = normalize_sha256(input_digest, legacy=schema in (None, 'science-result/1', 'science-result/2'))
            if schema == 'science-result/3' and 'geometry_sha256' in step:
                normalize_sha256(step['geometry_sha256'])
            rows.append({'environment':environment,'method':result['method'],'basis':result.get('basis'),
                         'task':step['task'],'energy_hartree':step.get('energy_hartree'),
                         'checks_passed':checks, 'scientific_validation':'not_assessed',
                         'source_schema':schema, 'input_sha256':input_digest})
        if checks is not True:
            rows.append({'environment':environment,'method':result.get('method'),
                         'task':'failure' if result.get('error') else 'unverified',
                         'scientific_validation':'not_assessed',
                         'checks_passed':checks, 'error':result.get('error')})
    return {'schema_version':'science-report/3','results':rows,'sources':sources}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--result',action='append',default=[],help='environment=path to standalone result.json')
    p.add_argument('--job',action='append',default=[],help='Job directory; read environment and result location from its receipts')
    p.add_argument('--output-dir',required=True)
    a=p.parse_args()
    if not a.result and not a.job: p.error('supply --job or --result')
    for directory in a.job:
        job = Path(directory).resolve()
        receipt = json.loads((job/'receipt.json').read_text())
        intent = json.loads((job.parents[2]/'operations/jobs'/f'{job.name}.json').read_text())
        if receipt.get('job_id') != job.name or intent.get('job_id') != job.name:
            raise ValueError('job identity does not match report source')
        cwd = Path(receipt['cwd']).resolve()
        if not cwd.is_relative_to(job): raise ValueError('job result directory is outside the Job')
        a.result.append(f"{intent['platform']}={cwd/'results/result.json'}")
    out=Path(a.output_dir);out.mkdir(parents=True,exist_ok=True)
    if any(out.iterdir()):
        raise ValueError('report output directory must be empty; refusing to overwrite existing files')
    report=build(a.result)
    with (out/'report.json').open('x') as stream:
        stream.write(json.dumps(report,indent=2,ensure_ascii=False,allow_nan=False)+'\n')
    text=['# Calculation report','','This report lists supplied evidence. Missing matrix cells remain unverified.','',
          'Runner checks do not establish a minimum, transition state, or mechanism. Scientific assessments are recorded separately.', '',
          '| Environment | Method | Basis | Step | Energy (hartree) | Runner checks |','| --- | --- | --- | --- | --- | --- |']
    for row in report['results']:
        cells=[row.get(k,'') for k in ['environment','method','basis','task','energy_hartree','checks_passed']]
        text.append('| '+' | '.join(str(v).replace('|','\\|').replace('\n',' ') for v in cells)+' |')
        if row.get('error'):text.extend(['',str(row['error']),''])
    text.extend(['','Absolute energies from different methods are not an accuracy ranking.','',
                 'Source file digests and input bindings are in report.json.'])
    with (out/'report.md').open('x') as stream:
        stream.write('\n'.join(text)+'\n')
    manifest_files = []
    for name in ('report.json', 'report.md'):
        member = out / name
        manifest_files.append({
            'ref': name,
            'sha256': file_sha256(member),
            'size_bytes': member.stat().st_size,
        })
    manifest = {
        'schema_version': 'ts-report-package/5',
        'files': manifest_files,
    }
    with (out/'package_manifest.json').open('x') as stream:
        stream.write(json.dumps(manifest, indent=2, ensure_ascii=False, allow_nan=False) + '\n')


if __name__=='__main__':main()
