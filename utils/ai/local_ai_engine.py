"""A classifier of solved cases, for the calls /api/ai/model/*. It is kept for
programs that use these calls: no answer of Netgen AI depends on it, those show
the solved cases of a device themselves."""
import logging
import pickle
import sys
import types
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


def _numpy_without_tests() -> None:
    """Server packages up to 0.5.438 have no tests of numpy, and scikit-learn
    needs one file of them to load."""
    try:
        import numpy._core.tests._natype  # noqa: F401
    except ImportError:
        tests, one = types.ModuleType("numpy._core.tests"), types.ModuleType("numpy._core.tests._natype")
        tests.__path__, tests._natype, one.pd_NA = [], one, None
        sys.modules.setdefault(tests.__name__, tests)
        sys.modules.setdefault(one.__name__, one)


class LocalAIEngine:
    def __init__(self, model_dir: str = "/opt/OSTG/ai_models"):
        self.model_dir = Path(model_dir)
        self.model_dir.mkdir(parents=True, exist_ok=True)

    def _save_model(self, model_name: str, model):
        with open(self.model_dir / f"{model_name}.pkl", 'wb') as f:
            pickle.dump(model, f)

    def _train_troubleshooting_model(self, training_data: List[Dict]) -> Any:
        """Raises when it can't be trained"""
        _numpy_without_tests()
        from sklearn.ensemble import RandomForestClassifier
        from sklearn.feature_extraction import DictVectorizer
        from sklearn.preprocessing import LabelEncoder

        vectorizer, labels = DictVectorizer(sparse=False), LabelEncoder()
        known = vectorizer.fit_transform([self._extract_features(c.get('symptoms') or {}) for c in training_data])
        model = RandomForestClassifier(n_estimators=100, random_state=42)
        model.fit(known, labels.fit_transform([c.get('root_cause') or 'unknown' for c in training_data]))
        model.vectorizer, model.label_encoder = vectorizer, labels
        self._save_model('troubleshooting_classifier', model)
        logger.info("Trained the classifier with %d cases", len(training_data))
        return model

    def _extract_features(self, symptoms: Dict) -> Dict:
        """Extract features from symptoms dictionary"""
        features = {
            'interface_down': 1 if symptoms.get('interface_down') else 0,
            'link_down': 1 if symptoms.get('link_down') else 0,
            'packet_loss': float(symptoms.get('packet_loss', 0)),
            'bgp_not_established': 1 if symptoms.get('bgp_not_established') else 0,
            'ospf_not_established': 1 if symptoms.get('ospf_not_established') else 0,
            'isis_not_established': 1 if symptoms.get('isis_not_established') else 0,
            'latency': float(symptoms.get('latency', 0)),
            'cpu_high': 1 if symptoms.get('cpu_high') else 0,
            'memory_high': 1 if symptoms.get('memory_high') else 0,
        }
        return features
