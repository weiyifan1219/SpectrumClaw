"""All grid coordinates are (z,y,x). This module has no access to a radio map."""
import numpy as np
from scipy.ndimage import maximum_filter
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra
from scipy.spatial.distance import cdist

STEP = 9.375
SCALE = np.array([100,150,150])/64
Z_LAYERS = np.array([4, 8, 12, 16, 20, 26, 32, 38, 44, 50, 56], dtype=int)
MODES = ('scan','random','variance','adaptive')
RATES = np.arange(1,6)
POINTS = 2132
BUDGET = np.rint(RATES*POINTS/100).astype(int)
MOVES = int(BUDGET[-1]-1)

def kernel(a,b):
    return np.exp(-cdist(a*SCALE,b*SCALE,'cityblock')/42)

class Airspace:
    def __init__(self,height):
        # 2.0 m vertical clearance above building footprints; edges verify full segment clearance.
        self.ceil = height.astype(np.float32) + 2.0
        ys = np.arange(2, 63, 4, dtype=int)
        xs = np.arange(2, 63, 4, dtype=int)
        zz, yy, xx = np.meshgrid(Z_LAYERS, ys, xs, indexing='ij')
        grid = np.stack([zz, yy, xx], axis=-1).reshape(-1, 3)
        self.nodes = grid[(grid[:,0]+.5)*SCALE[0]>self.ceil[grid[:,1],grid[:,2]]]
        self.ids = {tuple(p):i for i,p in enumerate(self.nodes)}
        z_next = {int(Z_LAYERS[k]): int(Z_LAYERS[k+1]) for k in range(len(Z_LAYERS)-1)}
        edges=[]
        for i,p in enumerate(self.nodes):
            z0, y0, x0 = int(p[0]), int(p[1]), int(p[2])
            if z0 in z_next:
                j = self.ids.get((z_next[z0], y0, x0))
                if j is not None and self.clear(p, self.nodes[j]):
                    edges.extend([(i,j),(j,i)])
            for dy, dx in ((4, 0), (0, 4)):
                q = np.array([z0, y0 + dy, x0 + dx], dtype=int)
                j = self.ids.get((z0, y0 + dy, x0 + dx))
                if j is not None and self.clear(p, q):
                    edges.extend([(i,j),(j,i)])
        if edges:
            self.graph=csr_matrix((np.ones(len(edges)),tuple(zip(*edges))),shape=(len(self.nodes),)*2)
        else:
            self.graph=csr_matrix((len(self.nodes),len(self.nodes)))

    def clear(self,a,b):
        z,y,x=np.minimum(a,b)
        _,v,u=np.maximum(a,b)
        return (z+.5)*SCALE[0]>self.ceil[y:v+1,x:u+1].max()

def corner_starts(space, n: int) -> np.ndarray:
    """Return n start node IDs cycling through reachable z=20 (or lowest z>=20) nodes nearest the 4 corners."""
    corners = [(2, 2), (2, 62), (62, 2), (62, 62)]
    z20 = np.where(space.nodes[:, 0] == 20)[0]
    pool = z20 if len(z20) >= 4 else np.where(space.nodes[:, 0] >= 20)[0]
    pts = space.nodes[pool]
    ids = []
    for cy, cx in corners:
        d2 = (pts[:, 1] - cy) ** 2 + (pts[:, 2] - cx) ** 2
        ids.append(int(pool[int(np.argmin(d2))]))
    return np.array([ids[i % 4] for i in range(n)], dtype=int)

class Belief:
    def __init__(self,nodes):
        self.nodes=nodes
        self.var=np.ones(len(nodes))
        self.surprise=np.zeros(len(nodes))
        self.columns=[]
        self.weights=[]
        self.mean=None
        self.pred=np.zeros((len(nodes),3))

    def observe(self,i,value):
        if not np.isfinite(value).all(): return
        if self.mean is None:
            self.mean=value.copy()
            self.pred[:]=value
        error=value-self.pred[i]
        k=kernel(self.nodes,self.nodes[i:i+1])[:,0]
        if self.columns:
            u=np.array(self.columns)
            k-=u[:,i]@u
        # Rank-one GP conditioning, fixed 0.02 normalized observation variance.
        scale=np.sqrt(self.var[i]+.02)
        col=k/scale
        self.columns.append(col)
        self.weights.append(error/scale)
        self.pred+=np.outer(col,self.weights[-1])
        self.var=np.maximum(0,self.var-col**2)
        dist=cdist(self.nodes*SCALE,self.nodes[i:i+1]*SCALE)[:,0]
        self.surprise=.96*self.surprise+min(np.mean(abs(error))/6,2)*np.exp(-dist/20)

def fly(space,mode,seed,sense):
    rng=np.random.default_rng(seed)
    start=(20,2 if seed%2==0 else 62,2 if seed%4<2 else 62)
    i=space.ids[start]
    belief=Belief(space.nodes)
    visits=np.zeros(len(space.nodes))
    route=[]; readings=[]
    sweep=[]
    for layer,z in enumerate([20,38,56]):
        for row in range(5):
            y=start[1]+(1 if start[1]==2 else -1)*(row if layer%2==0 else 4-row)*15
            y=2+4*round((y-2)/4)
            x=start[2] if (row+layer)%2 else 64-start[2]
            sweep.append(space.ids[z,y,64-x])
            sweep.append(space.ids[z,y,x])
    for step in range(MOVES+1):
        point=space.nodes[i]
        value=sense(tuple(point))
        route.append(point); readings.append(value)
        belief.observe(i,value)
        visits[i]+=1
        if step==MOVES: break
        if mode=='random':
            near=space.graph[i].indices
            fresh=near[visits[near]==0]
            if len(fresh):
                i=rng.choice(fresh)
            else:
                d=dijkstra(space.graph,indices=i)
                d[visits>0]=np.inf
                i=rng.choice(np.flatnonzero(d==d.min()))
            continue
        dist,prev=dijkstra(space.graph,indices=i,return_predecessors=True)
        if mode=='scan':
            while sweep[0]==i: sweep.pop(0)
            goal=sweep[0]
        else:
            ids=np.flatnonzero((dist>0)&(dist<=min(5,MOVES-step))&(visits==0))
            if not len(ids): ids=np.flatnonzero(dist==1)
            # Local posterior variance reduction per travel cost.
            K=kernel(space.nodes,space.nodes[ids])
            U=np.asarray(belief.columns)
            if U.size: K-=U.T@U[:,ids]
            weights=1+belief.surprise if mode=='adaptive' else np.ones(len(visits))
            score=(weights@(K*K))/(belief.var[ids]+.02)/(dist[ids]**.65)
            goal=ids[np.argmax(score+rng.uniform(0,1e-9,len(ids)))]
        while prev[goal]!=i: goal=prev[goal]
        i=goal
    return np.array(route),np.array(readings)

def transit(space,path):
    """Expand repeated-node transit between distinct sampling sites along valid airspace graph edges."""
    route=[path[0]]
    for a,b in zip(path,path[1:]):
        i,j=space.ids[tuple(a)],space.ids[tuple(b)]
        if space.graph[i,j]==0:
            _,pred=dijkstra(space.graph,indices=i,return_predecessors=True)
            mid=[]
            while pred[j]!=i:
                j=pred[j]
                if j<0: raise ValueError('disconnected')
                mid.append(space.nodes[j])
            route.extend(reversed(mid))
        route.append(b)
    return np.array(route)
