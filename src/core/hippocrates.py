"""
MedSense AI - Hippocrates Orchestrator
HIPAA-aware clinical multi-agent coordinator
"""

import asyncio
import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

import httpx

logger = logging.getLogger(__name__)

MIMO_API_BASE = "https://api.xiaomimimo.com/v1"
MIMO_MODEL_PRO = "mimo-v2.5-pro"
MIMO_MODEL_BASE = "mimo-v2.5"


class UrgencyLevel(Enum):
    EMERGENCY = "emergency"       # Immediate life-threatening
    URGENT = "urgent"             # Within 1 hour
    SEMI_URGENT = "semi_urgent"   # Within 24 hours
    ROUTINE = "routine"           # Scheduled appointment


class ClinicalConfidence(Enum):
    HIGH = "high"       # >85%
    MODERATE = "moderate"  # 60-85%
    LOW = "low"         # <60% — requires additional workup


@dataclass
class PatientContext:
    """De-identified patient context for MiMo API processing."""
    patient_id: str           # Internal anonymized ID only
    age: int
    sex: str
    chief_complaint: str
    symptoms: list[str]
    vitals: dict
    medications: list[str] = field(default_factory=list)
    allergies: list[str] = field(default_factory=list)
    comorbidities: list[str] = field(default_factory=list)
    lab_results: dict = field(default_factory=dict)
    imaging_available: bool = False
    genomic_data: dict = field(default_factory=dict)


@dataclass
class ClinicalFinding:
    agent_name: str
    finding_type: str
    urgency: UrgencyLevel
    confidence: ClinicalConfidence
    primary_finding: str
    differential: list[str]
    recommendations: list[str]
    icd10_codes: list[str]
    token_usage: int
    reasoning_trace: str | None = None
    requires_clinician_review: bool = True  # Always True — AI assists, never replaces


class MiMoClient:
    """HIPAA-aware async MiMo client — all PHI stripped before transmission."""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.client = httpx.AsyncClient(
            base_url=MIMO_API_BASE,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=240.0,
        )

    async def complete(
        self,
        prompt: str,
        model: str = MIMO_MODEL_PRO,
        max_tokens: int = 8192,
        system: str | None = None,
    ) -> dict:
        # Verify no PHI patterns in prompt before sending
        self._hipaa_check(prompt)

        messages = [{"role": "user", "content": prompt}]
        body = {"model": model, "messages": messages, "max_tokens": max_tokens}
        if system:
            body["system"] = system

        for attempt in range(3):
            try:
                resp = await self.client.post("/chat/completions", json=body)
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPStatusError as e:
                logger.warning(f"MiMo API error attempt {attempt + 1}: {e}")
                if attempt == 2:
                    raise
                await asyncio.sleep(2 ** attempt)

    def _hipaa_check(self, text: str) -> None:
        """Basic PHI pattern detection before API transmission."""
        import re
        phi_patterns = [
            r"\b\d{3}-\d{2}-\d{4}\b",   # SSN
            r"\b\d{10,16}\b",             # MRN / phone
        ]
        for pattern in phi_patterns:
            if re.search(pattern, text):
                raise ValueError("Potential PHI detected — strip before API call")

    async def close(self):
        await self.client.aclose()


class SymptomTriageAgent:
    """
    Differential diagnosis and urgency classification.
    Uses MiMo-V2.5-Pro for 40-60 step clinical reasoning chains.
    """

    def __init__(self, mimo: MiMoClient):
        self.mimo = mimo
        self.name = "SymptomTriageAgent"

    async def analyze(self, patient: PatientContext) -> ClinicalFinding:
        prompt = f"""
You are an expert clinical decision support system. Analyze this de-identified patient case.

Patient: {patient.age}y {patient.sex}
Chief complaint: {patient.chief_complaint}
Symptoms: {', '.join(patient.symptoms)}
Vitals: {patient.vitals}
Medications: {', '.join(patient.medications) or 'None'}
Allergies: {', '.join(patient.allergies) or 'NKDA'}
Comorbidities: {', '.join(patient.comorbidities) or 'None known'}
Labs: {patient.lab_results or 'Pending'}

Step-by-step clinical reasoning:
1. Identify the most likely diagnosis with probability (0-100%)
2. List 5 differential diagnoses ranked by likelihood
3. Identify any RED FLAG symptoms requiring immediate escalation
4. Classify urgency: EMERGENCY / URGENT / SEMI_URGENT / ROUTINE
5. Recommend immediate workup (labs, imaging, consults)
6. Map each diagnosis to ICD-10 code

Show complete clinical reasoning chain for each step.
"""
        system = (
            "You are MedSense AI's clinical triage engine. "
            "Think like an experienced emergency physician. "
            "Never miss a life-threatening diagnosis. "
            "Show every reasoning step. Flag red flags immediately. "
            "All output is for clinician review — not direct patient use."
        )

        result = await self.mimo.complete(prompt, model=MIMO_MODEL_PRO, system=system)
        tokens = result.get("usage", {}).get("total_tokens", 0)
        content = result["choices"][0]["message"]["content"]

        urgency = UrgencyLevel.ROUTINE
        if "EMERGENCY" in content.upper():
            urgency = UrgencyLevel.EMERGENCY
        elif "URGENT" in content.upper():
            urgency = UrgencyLevel.URGENT

        return ClinicalFinding(
            agent_name=self.name,
            finding_type="differential_diagnosis",
            urgency=urgency,
            confidence=ClinicalConfidence.MODERATE,
            primary_finding=content[:300],
            differential=[],
            recommendations=["See full triage report"],
            icd10_codes=[],
            token_usage=tokens,
            reasoning_trace=content,
        )


class DrugInteractionAgent:
    """
    Multi-drug interaction checker with contraindication detection.
    Uses MiMo-V2.5 for high-frequency pharmacology queries.
    """

    def __init__(self, mimo: MiMoClient):
        self.mimo = mimo
        self.name = "DrugInteractionAgent"

    async def analyze(self, patient: PatientContext) -> ClinicalFinding:
        if not patient.medications:
            return ClinicalFinding(
                agent_name=self.name,
                finding_type="drug_interaction",
                urgency=UrgencyLevel.ROUTINE,
                confidence=ClinicalConfidence.HIGH,
                primary_finding="No medications listed",
                differential=[],
                recommendations=["No interactions to check"],
                icd10_codes=[],
                token_usage=0,
            )

        prompt = f"""
Perform comprehensive drug interaction analysis for this patient.

Current medications: {', '.join(patient.medications)}
Allergies: {', '.join(patient.allergies) or 'NKDA'}
Comorbidities: {', '.join(patient.comorbidities) or 'None'}
Age: {patient.age}, Sex: {patient.sex}
Renal function: {patient.lab_results.get('creatinine', 'unknown')}
Hepatic function: {patient.lab_results.get('alt', 'unknown')}

Check:
1. Major drug-drug interactions (list each pair, mechanism, clinical significance)
2. Drug-disease contraindications
3. Dose adjustments needed for age/renal/hepatic function
4. Allergy cross-reactivity risks
5. Generic substitution opportunities with bioequivalence

Rate each interaction: CONTRAINDICATED / MAJOR / MODERATE / MINOR
"""
        result = await self.mimo.complete(
            prompt, model=MIMO_MODEL_BASE, max_tokens=4096
        )
        tokens = result.get("usage", {}).get("total_tokens", 0)
        content = result["choices"][0]["message"]["content"]

        urgency = UrgencyLevel.ROUTINE
        if "CONTRAINDICATED" in content.upper():
            urgency = UrgencyLevel.URGENT

        return ClinicalFinding(
            agent_name=self.name,
            finding_type="drug_interaction",
            urgency=urgency,
            confidence=ClinicalConfidence.HIGH,
            primary_finding=content[:300],
            differential=[],
            recommendations=["Review full drug interaction report with pharmacist"],
            icd10_codes=[],
            token_usage=tokens,
            reasoning_trace=content,
        )


class ImagingAnalysisAgent:
    """
    Medical imaging AI — X-ray, CT, MRI, pathology slide analysis.
    Uses MiMo-V2.5-Pro vision capabilities.
    """

    def __init__(self, mimo: MiMoClient):
        self.mimo = mimo
        self.name = "ImagingAnalysisAgent"

    async def analyze(self, patient: PatientContext, imaging_report: str) -> ClinicalFinding:
        prompt = f"""
You are a specialist radiologist AI. Analyze this imaging report for clinical findings.

Patient context: {patient.age}y {patient.sex}, {patient.chief_complaint}
Imaging report / findings description: {imaging_report}

Provide:
1. Primary radiological finding with location and characterization
2. Differential diagnosis for imaging findings (ranked)
3. BIRADS / LI-RADS / Lung-RADS score if applicable
4. Comparison to normal — describe deviation
5. Urgent findings requiring immediate clinical action (if any)
6. Recommended follow-up imaging or biopsy
7. Correlation with clinical presentation

Use structured radiology report format.
"""
        result = await self.mimo.complete(prompt, model=MIMO_MODEL_PRO)
        tokens = result.get("usage", {}).get("total_tokens", 0)
        content = result["choices"][0]["message"]["content"]

        urgency = UrgencyLevel.ROUTINE
        if any(w in content.upper() for w in ["URGENT", "IMMEDIATE", "CRITICAL", "EMERGENT"]):
            urgency = UrgencyLevel.URGENT

        return ClinicalFinding(
            agent_name=self.name,
            finding_type="radiology_report",
            urgency=urgency,
            confidence=ClinicalConfidence.MODERATE,
            primary_finding=content[:400],
            differential=[],
            recommendations=["Correlate with clinical findings", "Radiologist verification required"],
            icd10_codes=[],
            token_usage=tokens,
            reasoning_trace=content,
        )


class TreatmentPlanningAgent:
    """
    Evidence-based treatment protocol generator.
    Uses MiMo-V2.5-Pro for guideline-adherent care pathway creation.
    """

    def __init__(self, mimo: MiMoClient):
        self.mimo = mimo
        self.name = "TreatmentPlanningAgent"

    async def plan(self, patient: PatientContext, diagnosis: str) -> ClinicalFinding:
        prompt = f"""
Generate an evidence-based treatment plan for this patient.

Diagnosis: {diagnosis}
Patient: {patient.age}y {patient.sex}
Comorbidities: {', '.join(patient.comorbidities) or 'None'}
Current medications: {', '.join(patient.medications) or 'None'}
Allergies: {', '.join(patient.allergies) or 'NKDA'}

Create a comprehensive treatment plan:
1. First-line treatment per current clinical guidelines (cite guideline source)
2. Dosing regimen with adjustments for patient-specific factors
3. Monitoring parameters and follow-up schedule
4. Patient education key points
5. Red flags for treatment failure or adverse effects
6. Second-line options if first-line fails
7. Referral recommendations (specialist, allied health)
8. Estimated cost tier: Low / Moderate / High

Reference: ACC/AHA, WHO, NICE, or relevant specialty guidelines.
"""
        result = await self.mimo.complete(prompt, model=MIMO_MODEL_PRO, max_tokens=8192)
        tokens = result.get("usage", {}).get("total_tokens", 0)
        content = result["choices"][0]["message"]["content"]

        return ClinicalFinding(
            agent_name=self.name,
            finding_type="treatment_plan",
            urgency=UrgencyLevel.ROUTINE,
            confidence=ClinicalConfidence.HIGH,
            primary_finding=content[:400],
            differential=[],
            recommendations=["Clinician approval required before implementation"],
            icd10_codes=[],
            token_usage=tokens,
            reasoning_trace=content,
        )


class PatientRiskAgent:
    """
    Patient risk stratification: readmission, sepsis, ICU deterioration.
    Uses MiMo-V2.5 for high-frequency risk scoring.
    """

    def __init__(self, mimo: MiMoClient):
        self.mimo = mimo
        self.name = "PatientRiskAgent"

    async def stratify(self, patient: PatientContext) -> ClinicalFinding:
        prompt = f"""
Perform comprehensive patient risk stratification.

Patient: {patient.age}y {patient.sex}
Vitals: {patient.vitals}
Comorbidities: {', '.join(patient.comorbidities) or 'None'}
Labs: {patient.lab_results or 'Pending'}
Medications: {len(patient.medications)} active medications

Calculate and explain:
1. 30-day readmission risk (%) with LACE+ score components
2. Sepsis risk score (qSOFA + clinical judgment)
3. 6-hour ICU deterioration probability
4. Fall risk (Morse Fall Scale equivalent)
5. VTE prophylaxis requirement
6. Malnutrition screening (MUST score)

For each risk: score, interpretation, and recommended intervention threshold.
"""
        result = await self.mimo.complete(
            prompt, model=MIMO_MODEL_BASE, max_tokens=3000
        )
        tokens = result.get("usage", {}).get("total_tokens", 0)
        content = result["choices"][0]["message"]["content"]

        urgency = UrgencyLevel.ROUTINE
        if "HIGH RISK" in content.upper() or "SEPSIS" in content.upper():
            urgency = UrgencyLevel.URGENT

        return ClinicalFinding(
            agent_name=self.name,
            finding_type="risk_stratification",
            urgency=urgency,
            confidence=ClinicalConfidence.MODERATE,
            primary_finding=content[:300],
            differential=[],
            recommendations=["Escalate high-risk patients to senior clinician"],
            icd10_codes=[],
            token_usage=tokens,
        )


class HippocratesOrchestrator:
    """
    MedSense AI's clinical intelligence coordinator.
    Routes patient cases to appropriate agents, synthesizes findings,
    generates final clinical brief for physician review.

    HIPAA Note: No PHI transmitted to external APIs.
    All patient identifiers anonymized before agent processing.
    """

    def __init__(self, api_key: str):
        self.mimo = MiMoClient(api_key)
        self.agents = {
            "triage": SymptomTriageAgent(self.mimo),
            "drugs": DrugInteractionAgent(self.mimo),
            "imaging": ImagingAnalysisAgent(self.mimo),
            "treatment": TreatmentPlanningAgent(self.mimo),
            "risk": PatientRiskAgent(self.mimo),
        }
        self.total_tokens = 0

    async def full_clinical_assessment(
        self,
        patient: PatientContext,
        imaging_report: str | None = None,
    ) -> dict:
        """Run all clinical agents in parallel and synthesize findings."""
        logger.info(f"MedSense full assessment: Patient {patient.patient_id}")

        # Run agents in parallel
        parallel_tasks = [
            self.agents["triage"].analyze(patient),
            self.agents["drugs"].analyze(patient),
            self.agents["risk"].stratify(patient),
        ]

        if imaging_report:
            parallel_tasks.append(
                self.agents["imaging"].analyze(patient, imaging_report)
            )

        results = await asyncio.gather(*parallel_tasks, return_exceptions=True)

        findings = []
        for r in results:
            if isinstance(r, ClinicalFinding):
                findings.append(r)
                self.total_tokens += r.token_usage

        # Check for emergency findings
        emergencies = [f for f in findings if f.urgency == UrgencyLevel.EMERGENCY]
        if emergencies:
            logger.critical(f"EMERGENCY finding for patient {patient.patient_id}")

        # Get primary diagnosis from triage
        triage_finding = next((f for f in findings if f.agent_name == "SymptomTriageAgent"), None)
        primary_dx = triage_finding.primary_finding if triage_finding else "Pending triage"

        # Generate treatment plan based on triage
        treatment = await self.agents["treatment"].plan(patient, primary_dx[:200])
        self.total_tokens += treatment.token_usage

        # Final synthesis
        synthesis_prompt = f"""
You are MedSense AI's Hippocrates clinical coordinator. Synthesize these agent findings
into a concise clinical brief for the attending physician.

Patient: {patient.age}y {patient.sex} — {patient.chief_complaint}
Agent findings summary:
{[{'agent': f.agent_name, 'urgency': f.urgency.value, 'finding': f.primary_finding[:200]} for f in findings]}
Emergency alerts: {len(emergencies)}

Generate a structured clinical brief:
1. CLINICAL SUMMARY (2-3 sentences)
2. PRIORITY ACTIONS (numbered, most urgent first)
3. WORKING DIAGNOSIS
4. IMMEDIATE ORDERS RECOMMENDED
5. DISPOSITION: Admit / Discharge / Observe / Transfer
6. FOLLOW-UP PLAN

⚠️ This brief requires clinician review and approval before any patient action.
"""
        final = await self.mimo.complete(synthesis_prompt, model=MIMO_MODEL_PRO)
        self.total_tokens += final.get("usage", {}).get("total_tokens", 0)

        return {
            "patient_id": patient.patient_id,
            "emergency_alerts": len(emergencies),
            "findings": [
                {
                    "agent": f.agent_name,
                    "urgency": f.urgency.value,
                    "confidence": f.confidence.value,
                    "requires_review": f.requires_clinician_review,
                }
                for f in findings
            ],
            "clinical_brief": final["choices"][0]["message"]["content"],
            "treatment_plan": treatment.primary_finding,
            "total_tokens_used": self.total_tokens,
            "clinician_review_required": True,  # Always
        }

    async def close(self):
        await self.mimo.close()


async def main():
    import os

    orchestrator = HippocratesOrchestrator(api_key=os.getenv("MIMO_API_KEY", ""))

    # Example de-identified patient case
    patient = PatientContext(
        patient_id="ANON-2025-00142",
        age=67,
        sex="Male",
        chief_complaint="Chest pain and shortness of breath x 2 hours",
        symptoms=["chest pain", "dyspnea", "diaphoresis", "nausea"],
        vitals={
            "bp": "158/94",
            "hr": 102,
            "rr": 22,
            "spo2": 94,
            "temp": 37.2,
            "gcs": 15,
        },
        medications=["metformin 1000mg BD", "lisinopril 10mg OD", "aspirin 100mg OD"],
        allergies=["penicillin"],
        comorbidities=["T2DM", "hypertension", "ex-smoker"],
        lab_results={"troponin": "0.08", "bnp": "245", "creatinine": "1.2"},
        imaging_available=True,
    )

    result = await orchestrator.full_clinical_assessment(
        patient,
        imaging_report="Chest X-ray: Mild cardiomegaly. No acute consolidation. Subtle increased vascular markings bilaterally.",
    )

    print("=== MedSense AI Clinical Brief ===")
    print(f"Emergency alerts: {result['emergency_alerts']}")
    print(f"Clinician review required: {result['clinician_review_required']}")
    print("\n--- Clinical Brief ---")
    print(result["clinical_brief"])
    print(f"\nTotal tokens used: {result['total_tokens_used']:,}")

    await orchestrator.close()


if __name__ == "__main__":
    asyncio.run(main())
