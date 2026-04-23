import '@cloudscape-design/global-styles/index.css';
import { BrowserRouter, Routes, Route } from 'react-router-dom';
import { AuthProvider } from './auth/AuthProvider';
import { ProtectedRoute } from './auth/ProtectedRoute';
import { OntologyProvider } from './context/OntologyContext';
import { Layout } from './components/Layout';
import { OntologyPage } from './pages/OntologyPage';
import { NLPQueryPage } from './pages/NLPQueryPage';
import { SemanticQueryPage } from './pages/SemanticQueryPage';

export default function App() {
  return (
    <AuthProvider>
      <ProtectedRoute>
        <OntologyProvider>
          <BrowserRouter>
            <Routes>
              <Route element={<Layout />}>
                <Route path="/" element={<OntologyPage />} />
                <Route path="/nlp-query" element={<NLPQueryPage />} />
                <Route path="/semantic-query" element={<SemanticQueryPage />} />
              </Route>
            </Routes>
          </BrowserRouter>
        </OntologyProvider>
      </ProtectedRoute>
    </AuthProvider>
  );
}
