import { Link, Route, Routes } from "react-router-dom";
import ListPage from "./ListPage";
import DetailPage from "./DetailPage";
import SyncBadge from "./SyncBadge";

export default function App() {
  return (
    <>
      <header className="top">
        <Link to="/" className="brand">RotaCerta · Entregas</Link>
        <SyncBadge />
      </header>
      <main>
        <Routes>
          <Route path="/" element={<ListPage />} />
          <Route path="/entregas/:code" element={<DetailPage />} />
          <Route path="*" element={<p className="msg">Página não encontrada. <Link to="/">Voltar</Link></p>} />
        </Routes>
      </main>
    </>
  );
}
